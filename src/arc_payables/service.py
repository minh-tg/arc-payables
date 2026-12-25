from __future__ import annotations

import contextlib
import hashlib
import secrets
import time
import uuid
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from .cases import CLEARED, HUMAN_REVIEW, OPEN, case_items, draft_item, template_draft, validate_draft
from .contract_reads import ABOVE_PAYMENT_LIMIT, ABOVE_PERIOD_LIMIT, PAUSED
from .deliberation import build_case_draft_planner, build_decision_agent
from .domain import (
    PAYMENTS_STOPPED,
    AccountingEvidence,
    Decision,
    DecisionAction,
    InvoiceRecord,
    PaymentPermit,
    PaymentStatus,
    PaymentSubmission,
    ScreeningStatus,
    TreasurySnapshot,
    WorkflowState,
    is_simulated,
    local_day,
    recorded_moment,
    retry_backoff_seconds,
    units_to_usdc,
    utcnow,
)
from .policy import (
    FLAGGED_REASON,
    OVERRIDABLE_CHECKS,
    SCREENING_CHECK_CODES,
    DeterministicPolicy,
    RecordedInvoice,
    Reviews,
    accounting_source_consistency,
    approvals_needed,
    invoice_history,
    load_invoice_history,
    reviewable_checks,
    reviewer_key,
    reviewer_may_clear,
)
from .ports import AccountingConnector, AgentRecommendation, DecisionAgent, PaymentProvider, PermitSigner, Settlement
from .screening import FixtureScreeningProvider, ScreeningResult
from .settings import Settings
from .store import (
    DuplicateInvoiceNumber,
    InvoiceHasPayment,
    InvoiceIsPaid,
    InvoiceMovedOn,
    PaymentAlreadySettled,
    PaymentAttemptChanged,
    PaymentsStopped,
    ReviewerRevoked,
    ReviewPosition,
    SamePersonAgain,
    SQLiteEvidenceStore,
    canonical_json,
    invoice_to_dict,
)

#: Why an authorized payment with no transaction on record is not sent again, by its `withheld_reason`.
#: A send that timed out can still settle, so none of these may claim that it was never sent.
WITHHELD_SCREENING = "WITHHELD_SCREENING"
WITHHELD_WALLET_CHANGED = "WITHHELD_WALLET_CHANGED"
WITHHELD_CHECK_UNAVAILABLE = "WITHHELD_CHECK_UNAVAILABLE"
WITHHELD_CHECKS_FAILED = "WITHHELD_CHECKS_FAILED"
WITHHELD_REJECTED = "WITHHELD_REJECTED"
WITHHELD_STOPPED = "WITHHELD_STOPPED"
#: Why a payment is never booked by the app: the invoice is not what was paid. By `erp_error_code`.
PAID_FOR_ANOTHER_BILL = "PAID_FOR_ANOTHER_BILL"
PAID_ANOTHER_AMOUNT = "PAID_ANOTHER_AMOUNT"
BOOKING_MISMATCHES = {PAID_FOR_ANOTHER_BILL, PAID_ANOTHER_AMOUNT}


def fee_stays_unknown(payment: dict) -> bool:
    """A payment that is not booked because its fee could not be read, also when asked again.

    Right after a payment the fee is often not there yet, so the first miss is not worth telling anyone.
    """
    return (
        payment.get("confirmation_status") == "CONFIRMED"
        and payment.get("erp_status") == "DISABLED"
        and payment.get("erp_error_code") == "NETWORK_FEE_UNAVAILABLE"
        and int(payment.get("erp_attempts") or 0) >= 2
    )


#: What the payment contract does not allow now, as an error code and its text. By the provider's code.
CONTRACT_REFUSALS = {
    PAUSED: (
        "guard_paused",
        "The payment contract is paused. Whoever holds its treasurer key can start it again.",
    ),
    ABOVE_PAYMENT_LIMIT: (
        "above_contract_limit",
        "The amount is above the payment contract's limits, so it can't be paid from there.",
    ),
    ABOVE_PERIOD_LIMIT: (
        "contract_budget_used",
        "The amount is more than the payment contract still allows in this period. It has to wait for the next one.",
    ),
}

#: Checks an unsent payment does not have to pass again. When to pay was settled when it was authorized,
#: and so were the reserve and the limits on a supplier and a day, with this payment's amount counted.
RECENT_LIMITS = {"supplier_week_limit", "day_limit"}
NOT_ASKED_BEFORE_A_RESEND = {"payment_timing", "cash_reserve", "treasury_fresh"} | RECENT_LIMITS
_WITHHELD_OUTLOOK = (
    " No transaction was found for it, but one sent earlier can still arrive. Do not pay it another way "
    "until this payment has expired."
)
WITHHELD_REASONS = {
    WITHHELD_SCREENING: "Do not pay. This payment is on hold because the supplier no longer passes the screening."
    + _WITHHELD_OUTLOOK,
    WITHHELD_WALLET_CHANGED: "This payment is on hold because the supplier's wallet has changed."
    + _WITHHELD_OUTLOOK
    + " The invoice is then checked with the new wallet.",
    WITHHELD_CHECKS_FAILED: "Do not pay. This payment is on hold because a check that passed before fails now."
    + _WITHHELD_OUTLOOK
    + " The invoice then shows which check.",
    WITHHELD_REJECTED: "Do not pay. This payment is on hold because a reviewer rejected the invoice."
    + _WITHHELD_OUTLOOK,
    WITHHELD_STOPPED: "This payment is on hold because all payments are stopped. Once they are allowed again, "
    "it is checked again and can still go out." + _WITHHELD_OUTLOOK,
    WITHHELD_CHECK_UNAVAILABLE: "This payment is on hold because the checks could not run again. "
    "It is tried again until it expires. Check the connections to accounting and screening." + _WITHHELD_OUTLOOK,
}


#: States an unpaid invoice reaches without needing anyone. A match that starts to block ends them.
UNDECIDED_BY_A_PERSON = {WorkflowState.ELIGIBLE.value, WorkflowState.WAITING.value}


class WorkflowError(RuntimeError):
    def __init__(self, status_code: int, code: str, message: str):
        self.status_code = status_code
        self.code = code
        super().__init__(message)


def intake_key(external_id: str) -> str:
    """A stable idempotency key per payable, so repeated and different imports capture the same one once."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"arc-payables:intake:{external_id}"))


def _merged_fee(payment: dict, result: PaymentSubmission) -> dict[str, Any]:
    """Total cost across every operation of this settlement, merged with what was already known.

    Settling can take several on-chain operations, and a provider reporting a settlement's outcome
    generally names only *that* operation's fee while an allowance operation was measured earlier.
    Merging by stage keeps the total complete without double counting, because a repeated stage
    replaces its own entry. Replacing the whole breakdown instead would erase the allowance fee and
    understate our own cost — the direction that flatters the numbers and hides the mistake.
    """
    breakdown = dict(payment.get("fee_breakdown") or {})
    if not breakdown and payment.get("fee_units") is not None:
        # A record written before per-stage capture holds one figure, which is the settlement
        # operation's cost. Labelling it as that stage is what keeps it: without this the incoming
        # report would either replace a fee that was really measured, or - when the provider can
        # report nothing at all - erase it and silently record no cost.
        breakdown["guard"] = int(payment["fee_units"])
    failed_hash = payment.get("transaction_hash") if payment.get("state") == WorkflowState.FAILED.value else None
    if failed_hash and result.transaction_hash and result.transaction_hash != failed_hash:
        # Another transaction with the same permit paid. The failed one's fee is booked on its own.
        breakdown.pop("guard", None)
    if result.fee_breakdown:
        breakdown.update(result.fee_breakdown)
    elif result.fee_units is not None:
        # A provider answers an inspection about the settlement operation, so that is the stage a
        # bare figure updates. Replacing a stage with a fresh measurement is idempotent; replacing
        # the whole record is what loses the other stages.
        breakdown["guard"] = int(result.fee_units)
    if not breakdown:
        return {"fee_units": result.fee_units, "fee_breakdown": None}
    return {"fee_units": sum(breakdown.values()), "fee_breakdown": breakdown}


#: Seconds in which a payment marked as being sent is left to the request that sends it. Long enough for the few reads
#: before the sending, and a process that died there does not hold the invoice up for long.
SENDING_SECONDS = 60

CLOCK_AHEAD = (
    "By the blockchain's clock, the failed attempt could still go through, so nothing new was paid. "
    "If this stays, check the clock of this server."
)


def _refuse_on_replaced_attempt(method):
    """Turn a write about an attempt that was replaced meanwhile into a 409, not a crash.

    If another request confirmed the same payment first, there is nothing to report but the paid invoice.
    """
    import functools

    @functools.wraps(method)
    def guarded(self, invoice_id, *args, **kwargs):
        try:
            return method(self, invoice_id, *args, **kwargs)
        except PaymentAlreadySettled:
            return self.get_invoice(invoice_id)
        except PaymentAttemptChanged as exc:
            raise WorkflowError(
                409, "payment_attempt_changed", "Someone else changed this payment. Reload the page."
            ) from exc

    return guarded


def invoice_fingerprint(invoice: InvoiceRecord) -> str:
    raw = invoice_to_dict(invoice)
    raw.pop("created_at", None)
    raw.pop("id", None)
    return hashlib.sha256(canonical_json(raw).encode()).hexdigest()


def _current_checks(decision: dict[str, Any] | None, settings: Settings) -> list[dict[str, Any]]:
    """A stored decision's checks by the rules and settings in force now.

    Only what approve() accepts today is marked as overridable. A sanctions match is stored as passed
    once a reviewer accepted it, so where that is no longer allowed it counts as failed again.
    """
    reviewable = reviewable_checks(settings)
    current = []
    for check in (decision or {}).get("policy_checks", []):
        if "overridable" in check:
            check = {**check, "overridable": reviewer_may_clear(check, reviewable)}
        if check["code"] == "screening_flagged" and "screening_flagged" not in reviewable:
            check = {**check, "passed": False}
        current.append(check)
    return current


def _match_stands(checks: list[dict[str, Any]]) -> bool:
    """Whether a sanctions match fails that nobody may accept, among current checks."""
    return any(
        check["code"] == "screening_flagged" and not check.get("passed") and not check.get("overridable")
        for check in checks
    )


def _forbids_payment(items: list[dict[str, Any]]) -> bool:
    """Whether case items hold a sanctions match no reviewer may accept."""
    return any(item["check_code"] == "screening_flagged" and item["fix"] != HUMAN_REVIEW for item in items)


def _beyond_approval(checks: list[dict[str, Any]]) -> list[str]:
    """The failed current checks no approval can clear. An invoice that is not due yet only waits."""
    return [
        check["code"]
        for check in checks
        if not check.get("passed") and not check.get("overridable") and check["code"] != "payment_timing"
    ]


class APWorkflow:
    def __init__(
        self,
        store: SQLiteEvidenceStore,
        accounting: AccountingConnector,
        payment_provider: PaymentProvider,
        signer: PermitSigner,
        policy: DeterministicPolicy,
        settings: Settings,
        agent: DecisionAgent | None = None,
        screener=None,
        draft_planner=None,
    ):
        self.store = store
        self.accounting = accounting
        self.payment_provider = payment_provider
        self.signer = signer
        self.policy = policy
        self.settings = settings
        self.agent = agent if agent is not None else build_decision_agent(settings)
        self.screener = screener or FixtureScreeningProvider(store)
        self.draft_planner = draft_planner if draft_planner is not None else build_case_draft_planner(settings)

    def create_invoice(
        self, invoice: InvoiceRecord, idempotency_key: str, *, uploaded_by: dict[str, Any] | None = None
    ) -> tuple[InvoiceRecord, bool]:
        try:
            return self.store.create_invoice(invoice, idempotency_key, uploaded_by=uploaded_by)
        except ValueError as exc:
            raise WorkflowError(409, "duplicate_or_idempotency_conflict", str(exc)) from exc

    def import_invoice(self, external_id: str, idempotency_key: str) -> tuple[InvoiceRecord, bool]:
        try:
            invoice, evidence = self.accounting.import_invoice(external_id)
        except LookupError as exc:
            raise WorkflowError(404, "accounting_invoice_not_found", "This Purchase Invoice was not found.") from exc
        except Exception as exc:
            raise WorkflowError(
                502, "accounting_read_failed", "The invoice could not be read from ERPNext. Nothing was imported."
            ) from exc
        if evidence.corrects_invoice_ids:
            # A corrected copy keeps the number, so it belongs to the invoice of the cancelled bill. A rejection
            # or a payment there refuses the link, as it does for a person.
            known = self.store.find_invoice_by_number(invoice.supplier_id, invoice.invoice_number)
            if known and known.purchase_invoice_id in evidence.corrects_invoice_ids:
                try:
                    adopt_payee = self._payee_is_from_its_bill(known, invoice.invoice_payee_address)
                except Exception as exc:
                    raise WorkflowError(
                        502, "accounting_read_failed", "The cancelled bill could not be read. Nothing was imported."
                    ) from exc
                self.link_to_purchase_invoice(known.id, external_id, "automatic import", adopt_payee=adopt_payee)
                return self._invoice_or_404(known.id), False
        # Only the simulated ledger has payables that came from an uploaded file.
        uploader = getattr(self.accounting, "uploaded_by", None)
        return self.create_invoice(
            invoice, idempotency_key, uploaded_by=uploader(external_id) if uploader is not None else None
        )

    def _payee_is_from_its_bill(self, invoice: InvoiceRecord, corrected: str | None) -> bool:
        """Whether the wallet on this invoice was read from its bill, and not from a document someone uploaded.

        The bill is read only if the corrected one names another wallet.
        """
        if (
            invoice.source_document_hash
            or not invoice.purchase_invoice_id
            or invoice.invoice_payee_address == corrected
        ):
            return False
        bill, _evidence = self.accounting.import_invoice(invoice.purchase_invoice_id)
        return bill.invoice_payee_address == invoice.invoice_payee_address

    def evaluate(self, invoice_id: str, *, keep_rejection: bool = False) -> dict[str, Any]:
        """Evaluate an invoice on fresh evidence.

        A rejected invoice is refused: only a reviewer takes a rejection back, with reopen(). A paid
        invoice is refused too, because a new result can't change what was paid. One whose payment has not gone
        through is not: a reviewer can still reject it, and that stops the payment. The worker passes
        `keep_rejection` to get either back as it is, because skipping it is no error there.
        """
        invoice = self._invoice_or_404(invoice_id)
        # Read before the state is touched, so a rejection made from here on is seen as a new one.
        before = self.store.review_position(invoice_id)
        if self.rejected(invoice_id):
            if keep_rejection:
                return self.get_invoice(invoice_id)
            raise self._rejected_error()
        try:
            self.store.set_state(
                invoice_id, WorkflowState.EVIDENCE_CHECKING.value, "EVIDENCE_CHECKING_STARTED", {}, unless_paid=True
            )
        except InvoiceIsPaid as exc:
            if keep_rejection:
                return self.get_invoice(invoice_id)
            raise WorkflowError(
                409, "invoice_already_settled", "This invoice is already paid, so the checks don't run again."
            ) from exc
        position = before._replace(state=WorkflowState.EVIDENCE_CHECKING.value)
        try:
            context = self._load_context(invoice)
            decision = self._decide_now(invoice, context)
        except WorkflowError:
            raise
        except Exception as exc:
            self._evaluation_failed(invoice_id, "EVIDENCE_CHECKING_FAILED", exc, position)
            raise WorkflowError(
                503,
                "evidence_unavailable",
                "The accounting data or the balance could not be read. The invoice cannot be paid until this works.",
            ) from exc
        self._record_with_reviews(invoice, decision, context, position)
        return self.get_invoice(invoice_id)

    def _decide_now(self, invoice: InvoiceRecord, context: dict[str, Any]) -> Decision:
        recommendation = self.agent.recommend(self._agent_context(invoice, context))
        return self._decide(invoice, context, recommendation, self._active_approval(invoice.id))

    def _record_decision(
        self,
        invoice: InvoiceRecord,
        decision: Any,
        context: dict[str, Any],
        unchanged_since: ReviewPosition | None = None,
        reopening: dict[str, Any] | None = None,
    ) -> None:
        """Store a decision and bring the case in step, so a refused payment opens one as well."""
        recorded = decision.to_dict()
        state = self._state_for_decision(decision.action)
        self.store.save_evaluation(
            invoice.id,
            recorded,
            state.value,
            self._snapshot(invoice, context),
            unchanged_since=unchanged_since,
            reopening=reopening,
        )
        self._sync_case(invoice, recorded)
        payment = self.store.get_payment(invoice.id)
        if payment and payment.get("needs_evaluation") and payment.get("state") == WorkflowState.FAILED.value:
            self.store.mark_payment_evaluated(invoice.id, payment["payment_id"])

    def _record_with_reviews(
        self, invoice: InvoiceRecord, decision: Any, context: dict[str, Any], position: ReviewPosition
    ) -> None:
        """Store a decision made since `position` was read.

        A person can review the invoice in that time. If that rejected it, the rejection stands and nothing is
        stored. After any other review the decision is out of date, so it is made again on fresh evidence.
        The state is left alone meanwhile, because the invoice can be payable or paid by then.
        """
        started = position
        while True:
            try:
                self._record_decision(invoice, decision, context, unchanged_since=position)
                return
            except InvoiceIsPaid:
                return  # It was paid while the checks ran, and keeps the result it was paid on.
            except InvoiceMovedOn:
                reviews, position = position.reviews, self.store.review_position(invoice.id)
            if position.reviews == reviews:
                continue
            if self.rejected(invoice.id):
                self.store.restore_rejection(invoice.id)
                return
            invoice = self._invoice_or_404(invoice.id)
            try:
                context = self._load_context(invoice)
                decision = self._decide_now(invoice, context)
            except WorkflowError:
                raise
            except Exception as exc:
                self._evaluation_failed(invoice.id, "EVIDENCE_CHECKING_FAILED", exc, started)
                raise WorkflowError(
                    503,
                    "evidence_unavailable",
                    "A reviewer changed this invoice, but the checks could not run again.",
                ) from exc

    def rejected(self, invoice_id: str) -> bool:
        """Whether a reviewer's rejection is the last word on this invoice.

        Approving ends it at once, because the evaluation that follows can fail. Reopening ends it with its
        evaluation.
        """
        return self.store.rejection_stands(invoice_id)

    @staticmethod
    def _rejected_error() -> WorkflowError:
        return WorkflowError(
            409, "rejected_by_reviewer", "A reviewer rejected this invoice. A reviewer has to reopen it first."
        )

    def reopen(self, invoice_id: str, review: dict[str, Any]) -> dict[str, Any]:
        """Take a rejection back on a reviewer's word, together with a fresh evaluation.

        It approves nothing: every check runs on fresh evidence, and one a reviewer has to accept still
        asks for that. The caller has checked that the request comes from a reviewer. When the evidence cannot
        be read, nothing is stored and the rejection stands.
        """
        invoice = self._invoice_or_404(invoice_id)
        position = self.store.review_position(invoice_id)
        if not self.rejected(invoice_id):
            raise WorkflowError(409, "not_rejected", "Only an invoice a reviewer rejected can be reopened.")
        try:
            context = self._load_context(invoice)
            decision = self._decide_now(invoice, context)
        except WorkflowError:
            raise
        except Exception as exc:
            raise WorkflowError(
                503,
                "evidence_unavailable",
                "The checks could not run, so the invoice stays rejected. Try again.",
            ) from exc
        try:
            self._record_decision(invoice, decision, context, unchanged_since=position, reopening=review)
        except InvoiceMovedOn as exc:
            raise WorkflowError(
                409,
                "invoice_changed",
                "The invoice changed in the meantime and was not reopened. Reload the page.",
            ) from exc
        except ReviewerRevoked as exc:
            raise WorkflowError(
                403, "reviewer_revoked", "Your reviewer access was removed. The invoice was not reopened."
            ) from exc
        return self.get_invoice(invoice_id)

    def _evaluation_failed(self, invoice_id: str, event: str, error: Exception, position: ReviewPosition) -> None:
        """Mark an invoice whose evidence could not be read, unless a review has given it another result."""
        if self.store.review_position(invoice_id).reviews != position.reviews:
            self.store.restore_rejection(invoice_id)
            if self.store.get_state(invoice_id) != WorkflowState.EVIDENCE_CHECKING.value:
                return
        with contextlib.suppress(InvoiceIsPaid):
            # The payment can have gone through since. Its own state says more than this failure.
            self.store.set_state(
                invoice_id,
                WorkflowState.NEEDS_RECONCILIATION.value,
                event,
                {"error_type": type(error).__name__},
                unless_paid=True,
            )

    def _sync_case(self, invoice: InvoiceRecord, decision: dict[str, Any]) -> None:
        """Keep the invoice's case file in step with the decision that was just recorded.

        A case exists while an evaluation leaves the invoice escalated or held with a failing check,
        and it is cleared as soon as an evaluation fails nothing. Clearing is not an approval and
        does not move the invoice: the decision, the state machine and the payment path are
        untouched by anything here.
        """
        payment = self.store.get_payment(invoice.id)
        if payment is not None and payment.get("state") != WorkflowState.FAILED.value:
            # A settled or in-flight invoice cannot be corrected into a payment, so a case on it would
            # read as outstanding work that does not exist. A failed payment is different: the invoice
            # is still owed and can be paid again, so its held checks need an owner like any other.
            return
        failing = [check for check in decision.get("policy_checks", []) if not check.get("passed")]
        held = decision.get("action") in {DecisionAction.ESCALATE.value, DecisionAction.HOLD.value} and bool(failing)
        case = self.store.case_row(invoice.id)
        if not held:
            if case is not None and case["status"] == OPEN:
                self.store.replace_case(invoice.id, CLEARED, decision["evidence_hash"], [])
            return
        items = case_items(failing, invoice)
        if case is None:
            if self.store.open_case(invoice.id, decision["evidence_hash"], items, event="case_opened"):
                self._draft_case(invoice, items)
            return
        if case["status"] != OPEN:
            self.store.replace_case(invoice.id, OPEN, decision["evidence_hash"], items, event="case_opened")
            self._draft_case(invoice, items)
            return
        before = self.store.case_items(invoice.id)
        if case["fingerprint"] != decision["evidence_hash"] or before != items:
            # A match that starts to block counts as a new opening for alerts, because the last one asked
            # for a review or a record.
            blocks = _forbids_payment(items) and not _forbids_payment(before)
            self.store.replace_case(
                invoice.id,
                OPEN,
                decision["evidence_hash"],
                items,
                event="screening_match_blocks" if blocks else None,
            )
            self._draft_case(invoice, items)

    def _draft_case(self, invoice: InvoiceRecord, items: list[dict[str, Any]]) -> None:
        """Write the case's one unsent draft note, from the planner or the template.

        The note is written when a case opens or its items change, never on a read. A planner that
        is missing, slow or unusable is not an error: the deterministic template is stored instead,
        so the card can never show raw model output. This is advisory text only, and nothing here
        sends it, approves anything, or touches a check, an approval or a payment.
        """
        item = draft_item(items)
        if item is None:
            self.store.set_case_draft(invoice.id, None)
            return
        max_chars = int(self.settings.case_draft_max_chars)
        untrusted = invoice.source_text or ""
        text = None
        source = "template"
        if self.draft_planner is not None:
            try:
                payload, _problem = self.draft_planner.draft_case_note(item, untrusted, max_chars)
            except Exception:
                payload = None
            if payload is not None:
                text, _problem = validate_draft(payload, item, untrusted, max_chars)
                if text is not None:
                    source = "model"
        if text is None:
            text = template_draft(item)
        self.store.set_case_draft(
            invoice.id,
            {
                "text": text,
                "source": source,
                "check_code": item["check_code"],
                "owner_role": item["owner_role"],
                "created_at": utcnow().isoformat(),
            },
        )

    def invoices_behind_screening_policy(self) -> list[str]:
        """Unpaid invoices whose stored decision accepts, or offers, a match the settings now forbid."""
        return [
            invoice_id
            for invoice_id, decision in self.store.decisions_with_check("screening_flagged")
            if self._behind_screening_policy(invoice_id, decision)
        ]

    def invoices_to_catch_up(self) -> list[str]:
        """Invoices whose decision or case is out of date for a reason no evidence shows.

        A tightened screening policy, a withheld payment that has closed, or a process that stopped
        between storing a sanctions match and opening its case.
        """
        due = [*self.invoices_behind_screening_policy(), *self.store.failed_payments_to_evaluate()]
        due += [
            invoice_id
            for invoice_id, decision in self.store.decisions_with_check("screening_flagged")
            if self._case_lags(invoice_id, decision)
        ]
        return list(dict.fromkeys(due))

    def _recent_limit_has_room(self, invoice: InvoiceRecord, stored: dict | None, context: dict[str, Any]) -> bool:
        """Whether a limit on recent payments that stopped this invoice no longer does.

        Time passes and settings change without any change in the evidence.
        """
        failed = {check["code"] for check in (stored or {}).get("policy_checks", []) if not check["passed"]}
        stopped_by = failed & RECENT_LIMITS
        if not stopped_by:
            return False
        neutral = AgentRecommendation(DecisionAction.ESCALATE.value, "Only the limits are asked.", ())
        now = self._decide(invoice, context, neutral, self._active_approval(invoice.id) or [])
        return any(check.passed for check in now.checks if check.code in stopped_by)

    def _case_lags(self, invoice_id: str, decision: dict[str, Any]) -> bool:
        """Whether a recorded match nobody may accept is missing from an unpaid invoice's open case."""
        if decision.get("action") == DecisionAction.PAY_NOW.value or not _match_stands(decision["policy_checks"]):
            return False
        payment = self.store.get_payment(invoice_id)
        if payment is not None and payment.get("state") != WorkflowState.FAILED.value:
            return False
        if self.rejected(invoice_id):
            return False
        case = self.store.case_row(invoice_id)
        return case is None or case["status"] != OPEN or not _forbids_payment(self.store.case_items(invoice_id))

    def _match_withdrawn(self, invoice_id: str, decision: dict[str, Any] | None) -> bool:
        """Whether an unpaid invoice's stored decision accepts, or offers, a match the settings now forbid."""
        if not _match_stands(_current_checks(decision, self.settings)):
            return False
        if _match_stands((decision or {}).get("policy_checks", [])):
            return False
        payment = self.store.get_payment(invoice_id)
        return payment is None or payment.get("state") == WorkflowState.FAILED.value

    def _behind_screening_policy(self, invoice_id: str, decision: dict[str, Any] | None) -> bool:
        if not self._match_withdrawn(invoice_id, decision):
            return False
        # A rejected invoice is not going to be paid. Evaluating it would put it back in front of a reviewer.
        return not self.rejected(invoice_id)

    def recheck_case(self, invoice_id: str) -> dict[str, Any]:
        """Re-read the evidence behind an open case, and re-evaluate only when it changed.

        The worker polls because the accounting system pushes nothing. Only a change in the evidence
        the decision read causes another evaluation, so a pass that finds nothing new writes
        nothing. The re-evaluation is the same call a person would make: the policy, the evidence
        hash, the approval binding and the state machine are untouched, and nothing here approves,
        waives, authorizes or pays anything.

        The other reasons are those of invoices_to_catch_up, because the evidence does not show them. They
        apply to an invoice without an open case too.

        Returns whether anything changed and what the case looks like afterwards. Any other invoice
        without an open case is left alone.
        """
        from .policy import compute_evidence_hash

        # Read first. The evidence takes a few requests, and a reviewer can decide while they run.
        position = self.store.review_position(invoice_id)
        case = self.store.case_row(invoice_id)
        if self.rejected(invoice_id):
            # Only a reviewer takes a rejection back. Doing it here could make the
            # invoice payable, and an automatic payment would follow without anyone having agreed to it.
            closed = self.store.get_payment(invoice_id) or {}
            if closed.get("needs_evaluation") and closed.get("state") == WorkflowState.FAILED.value:
                # The rejection answers it. Left pending, it would take an action from every pass.
                self.store.mark_payment_evaluated(invoice_id, closed["payment_id"])
            return {"changed": False, "status": case["status"] if case else None, "action": None}
        stored = self.store.get_decision(invoice_id)
        payment = self.store.get_payment(invoice_id) or {}
        due = self._behind_screening_policy(invoice_id, stored) or (
            payment.get("state") == WorkflowState.FAILED.value and bool(payment.get("needs_evaluation"))
        )
        if not due and stored and self._case_lags(invoice_id, stored):
            # The decision is current and only its case is missing, so there is nothing to evaluate.
            self._sync_case(self._invoice_or_404(invoice_id), stored)
            return {"changed": True, "status": OPEN, "action": stored.get("action")}
        if not due and (case is None or case["status"] != OPEN):
            return {"changed": False, "status": case["status"] if case else None, "action": None}
        invoice = self._invoice_or_404(invoice_id)
        try:
            context = self._load_context(invoice)
        except WorkflowError:
            raise
        except Exception as exc:
            raise WorkflowError(
                503,
                "evidence_unavailable",
                "The accounting data or the balance could not be read. The invoice stays on hold.",
            ) from exc
        fingerprint = compute_evidence_hash(invoice, context["accounting"], context["treasury"], context["screening"])
        due = due or self._recent_limit_has_room(invoice, stored, context)
        if not due and case is not None and fingerprint == case["fingerprint"]:
            self.store.set_case_checked(invoice_id)
            decision = self.store.get_decision(invoice_id) or {}
            return {"changed": False, "status": OPEN, "action": decision.get("action")}
        try:
            fresh = self._decide_now(invoice, context)
        except Exception as exc:
            # Decided from the evidence read above and recorded only on success. evaluate() would mark an
            # invoice nobody paid as needing reconciliation when it fails.
            raise WorkflowError(
                503, "evidence_unavailable", "The checks could not run. The invoice stays on hold."
            ) from exc
        try:
            self._record_decision(invoice, fresh, context, unchanged_since=position)
        except InvoiceMovedOn:
            # Whoever moved it has the newer answer. If anything is still due, the next pass finds it.
            decision = self.store.get_decision(invoice_id) or {}
            return {"changed": False, "status": case["status"] if case else None, "action": decision.get("action")}
        if not due:
            self.store.record_case_event(invoice_id, "source_changed")
        decision = self.store.get_decision(invoice_id) or {}
        failing = any(not check.get("passed") for check in decision.get("policy_checks", []))
        if self.store.case_row(invoice_id) is not None:
            self.store.record_case_event(invoice_id, "recheck_still_failing" if failing else "recheck_cleared")
            self.store.set_case_checked(invoice_id)
        return {"changed": True, "status": OPEN if failing else CLEARED, "action": decision.get("action")}

    def case_items(self, invoice_id: str) -> list[dict[str, Any]]:
        """The case's items by today's rule, for anything that shows them."""
        from .cases import current_items

        items = current_items(self.store.case_items(invoice_id), reviewable_checks(self.settings))
        decision = self.store.get_decision(invoice_id)
        if self._match_withdrawn(invoice_id, decision) and not _forbids_payment(items):
            # The match was accepted, so the stored case does not list it, and it counts again.
            match = [
                check for check in _current_checks(decision, self.settings) if check["code"] == "screening_flagged"
            ]
            items = [*case_items(match, self._invoice_or_404(invoice_id)), *items]
        return items

    def get_case(self, invoice_id: str) -> dict[str, Any] | None:
        """The invoice's exception case, or None when it has none. Read-only."""
        from .cases import case_payload

        row = self.store.case_row(invoice_id)
        if row is None:
            return None
        items = self.case_items(invoice_id)
        if row["status"] == CLEARED and items:
            # Cleared by accepting a match that counts again. The worker reopens it on its next pass.
            row = {**row, "status": OPEN}
        return case_payload(row, items, self.store.case_events(invoice_id), rejected=self.rejected(invoice_id))

    def _active_approval(self, invoice_id: str, approvals: list | None = None) -> list | None:
        """The reviews that still count: none from before the latest rejection, and with individual sign-in
        none by someone who is no longer an approver. The rejection ends the earlier ones for good, also when
        the person who made it has left since."""
        approvals = self.store.get_approval(invoice_id) if approvals is None else approvals
        if not approvals:
            return approvals
        rejections = [index for index, record in enumerate(approvals) if not record.get("approved")]
        approvals = approvals[rejections[-1] :] if rejections else approvals
        if self.settings.auth_mode != "oidc":
            return approvals
        return [record for record in approvals if self.still_approver(record)]

    def still_approver(self, record: dict[str, Any]) -> bool:
        """Whether whoever gave this agreement may still give it: with individual sign-in, an approver who was
        not removed. A shared token names nobody, so there it always counts."""
        actor = record.get("reviewer_identity") or {}
        return self._has_approver_role(record) and not (
            self.settings.auth_mode == "oidc" and self.store.auth_subject_revoked(actor["issuer"], actor["subject"])
        )

    def _has_approver_role(self, record: dict[str, Any]) -> bool:
        """The part of still_approver() that only needs the settings."""
        if self.settings.auth_mode != "oidc":
            return True
        actor = record.get("reviewer_identity") or {}
        return (
            actor.get("issuer") == self.settings.oidc_issuer
            and actor.get("mfa_verified") is True
            and "approver" in self.settings.oidc_subject_roles.get(actor.get("subject") or "", ())
        )

    def owed_usdc(self, invoice: InvoiceRecord) -> int | None:
        """What the invoice costs in USDC units, or None when there is no exchange rate for its currency."""
        return self.policy.converter.settlement_amount_usdc(invoice.amount_units, invoice.currency)

    def _reviews(self, invoice: InvoiceRecord, decision: dict[str, Any]) -> Reviews:
        """The approvals that count towards this stored decision, by the settings in force now."""
        amount = self.policy.converter.settlement_amount_usdc(invoice.amount_units, invoice.currency)
        return Reviews.in_force(
            self._active_approval(invoice.id),
            decision["evidence_hash"],
            decision.get("review_hash") or "",
            # The decision also counted what the supplier got this week. Turning the rule off ends that too.
            max(approvals_needed(self.settings, amount), decision.get("approvals_needed", 1))
            if self.settings.second_approver_from_units is not None
            else 1,
        )

    @staticmethod
    def _refuse_another_result(decision: dict[str, Any] | None, **seen: str | None) -> None:
        """Refuse a request about a result that is no longer the stored one.

        The worker or someone else can run the checks while a person still looks at the old result. `seen` holds the
        hashes of what that person saw. A caller that sends none acts on the newest result.
        """
        if any(value is not None and (decision or {}).get(name) != value for name, value in seen.items()):
            raise WorkflowError(
                409,
                "result_changed",
                "Something changed on this invoice since you looked at it. Look at the new result first, then decide.",
            )

    def approve(self, invoice_id: str, approval: dict[str, Any]) -> dict[str, Any]:
        invoice = self._invoice_or_404(invoice_id)
        position = self.store.review_position(invoice_id)
        decision = self._effective_decision(self.store.get_decision(invoice_id), self.store.get_payment(invoice_id))
        self._refuse_another_result(
            decision, review_hash=approval.get("review_hash"), evidence_hash=approval.get("evidence_hash")
        )
        if not decision or decision.get("action") != DecisionAction.ESCALATE.value:
            raise WorkflowError(409, "not_escalated", "This invoice does not need a reviewer.")
        # By the settings in force now: a decision stored before screening was tightened still marks its
        # match as reviewable, and accepting that would put a meaningless approval in the audit trail.
        checks = _current_checks(decision, self.settings)
        required = {
            check["code"]
            for check in checks
            if check.get("requires_human") and check.get("overridable") and not check.get("passed")
        }
        supplied = set(approval.get("acknowledged_checks", []))
        if not supplied.issubset(OVERRIDABLE_CHECKS):
            raise WorkflowError(422, "invalid_review_scope", "The approval names a check that does not exist.")
        if not supplied.issubset(required):
            # Acknowledging a check that is not currently reviewable - for example a sanctions
            # hit or a missing ERP link - would record a meaningless approval in the audit
            # trail, so it is rejected outright rather than silently ignored.
            not_reviewable = sorted(supplied - required)
            raise WorkflowError(
                422,
                "invalid_review_scope",
                f"A reviewer cannot accept these: {', '.join(not_reviewable)}.",
            )
        # A stale balance is the exception: the evaluation below reads a fresh one.
        blocking = [code for code in _beyond_approval(checks) if code != "treasury_fresh"]
        if approval.get("approved") and blocking:
            # Such an approval releases nothing, so it must not stand in the audit trail as if it had.
            raise WorkflowError(
                409,
                "blocked_by_evidence",
                f"These problems have to be fixed first: {', '.join(sorted(blocking))}. Then run the checks again.",
            )
        if approval.get("approved") and not required.issubset(supplied):
            missing = sorted(required - supplied)
            raise WorkflowError(422, "incomplete_review", f"These still have to be accepted: {', '.join(missing)}.")
        if not approval.get("approved") and supplied:
            raise WorkflowError(422, "invalid_rejection_scope", "A rejection cannot accept problems at the same time.")
        if approval.get("approved"):
            reviews = self._reviews(invoice, decision)
            accepted_by = {reviewer_key(given) for given in reviews.accepted_by(required)}
            if len(accepted_by) < reviews.needed and reviewer_key(approval) in accepted_by:
                # Counting it would change nothing, and the audit trail would read as if two had approved.
                raise WorkflowError(
                    409, "second_approver_needed", "You already approved this. A second person has to approve it too."
                )
        record = {
            "reviewer": approval["reviewer"],
            "approved": bool(approval["approved"]),
            "note": approval["note"],
            "acknowledged_checks": sorted(supplied),
            "created_at": utcnow().isoformat(),
            "evidence_hash": decision["evidence_hash"],
            "review_hash": decision.get("review_hash"),
        }
        if approval.get("reviewer_identity"):
            record["reviewer_identity"] = approval["reviewer_identity"]
        try:
            if record["approved"]:
                self.store.record_approval(invoice_id, record)
            else:
                self.store.record_approval(invoice_id, record, rejected=decision, unchanged_since=position)
        except InvoiceIsPaid as exc:
            raise WorkflowError(
                409, "invoice_already_settled", "This invoice is already paid, so nobody has to review it any more."
            ) from exc
        except InvoiceMovedOn:
            # A newer decision can hold a sanctions match this one lacks. The rejection is about that one now.
            return self.approve(invoice_id, approval)
        except ReviewerRevoked as exc:
            raise WorkflowError(
                403, "reviewer_revoked", "Your reviewer access was removed. Nothing was approved."
            ) from exc
        if not record["approved"]:
            # The stored decision may still have said to pay. It is now the one the reviewer saw and
            # rejected, and its case has to list the same checks.
            self._sync_case(self._invoice_or_404(invoice_id), decision)
            payment = self.store.get_payment(invoice_id)
            if payment and payment.get("needs_evaluation") and payment.get("state") == WorkflowState.FAILED.value:
                # A person has decided. Evaluating it later would put it back in front of a reviewer.
                self.store.mark_payment_evaluated(invoice_id, payment["payment_id"])
            return self.get_invoice(invoice_id)
        # It can be paid or rejected by now. The approval is stored, so that is no error.
        return self.evaluate(invoice_id, keep_rejection=True)

    def own_addresses(self) -> frozenset[str]:
        """Addresses that can never be a supplier's: the paying wallet, the guard and the token, in lower case."""
        provider = self.payment_provider
        found = (getattr(provider, "wallet_address", None), getattr(provider, "guard_address", None))
        return frozenset(address.lower() for address in (*found, self.settings.network.usdc) if address)

    @staticmethod
    def _linked_too_late() -> WorkflowError:
        return WorkflowError(
            409, "invoice_already_settled", "This invoice already has a payment and cannot be linked to another bill."
        )

    def link_to_purchase_invoice(
        self, invoice_id: str, purchase_invoice_id: str, reviewer: str, *, adopt_payee: bool = False
    ) -> dict[str, Any]:
        """Match a captured invoice to an ERPNext payable record.

        The accounting record is the source of truth, so the payable fields (amount, currency,
        lines, order/receipt links, dates, invoice reference) are adopted from it. The captured
        values are preserved in the audit event and any difference is recorded. The captured
        payee field is deliberately kept as untrusted evidence for the payee comparison. Only an invoice whose
        payee was read from a bill that has been corrected since takes the new one, with `adopt_payee`.

        A reviewer can therefore never make a capture payable by approving it: authorization
        afterwards is bound to the adopted accounting record, the trusted supplier wallet, and
        the deterministic policy result.
        """
        invoice = self._invoice_or_404(invoice_id)
        if self.rejected(invoice_id):
            # Linking evaluates the invoice, which would take the rejection back.
            raise self._rejected_error()
        existing_payment = self.store.get_payment(invoice_id)
        if existing_payment and existing_payment.get("state") != WorkflowState.FAILED.value:
            # A failed payment leaves the invoice owed, and correcting its link is part of fixing it.
            raise self._linked_too_late()
        if existing_payment and purchase_invoice_id != invoice.purchase_invoice_id:
            # Until its permit is dead, the failed payment can still pay the bill it was made for. That bill would be free
            # to be imported again after the link, and could then be paid twice.
            try:
                settled = self._check_failed_attempt_is_dead(invoice, existing_payment) is not None
            except PaymentAlreadySettled:
                settled = True  # Another request confirmed it at the same moment.
            if settled:
                raise WorkflowError(
                    409,
                    "invoice_already_settled",
                    "The payment went through after all, so this invoice stays with the bill it paid. Reload the page.",
                )
        try:
            payable, evidence = self.accounting.import_invoice(purchase_invoice_id)
        except LookupError as exc:
            raise WorkflowError(
                404, "accounting_invoice_not_found", "This Purchase Invoice was not found in ERPNext."
            ) from exc
        except WorkflowError:
            raise
        except Exception as exc:
            raise WorkflowError(
                502, "accounting_read_failed", "The bill could not be read from ERPNext. Nothing was linked."
            ) from exc

        if payable.supplier_id != invoice.supplier_id:
            raise WorkflowError(
                409,
                "supplier_mismatch",
                "This bill belongs to a different supplier.",
            )
        existing = self.store.find_invoice_by_number(payable.supplier_id, payable.invoice_number)
        if existing and existing.id != invoice.id:
            raise WorkflowError(
                409,
                "duplicate_invoice_number",
                "There is already an invoice with this number from this supplier.",
            )

        captured = {
            "invoice_number": invoice.invoice_number,
            "amount": units_to_usdc(invoice.amount_units),
            "currency": invoice.currency,
            "due_date": invoice.due_date.isoformat(),
            "line_count": len(invoice.lines),
            "purchase_order_ids": list(invoice.purchase_order_ids),
            "receipt_ids": list(invoice.receipt_ids),
        }
        differences: list[str] = []
        if invoice.invoice_number != payable.invoice_number:
            differences.append("invoice_number")
        if invoice.amount_units != payable.amount_units:
            differences.append("amount")
        if invoice.currency.upper() != payable.currency.upper():
            differences.append("currency")
        if invoice.due_date != payable.due_date:
            differences.append("due_date")
        if sorted(invoice.purchase_order_ids) != sorted(payable.purchase_order_ids):
            differences.append("purchase_order_ids")
        if sorted(invoice.receipt_ids) != sorted(payable.receipt_ids):
            differences.append("receipt_ids")
        if adopt_payee and invoice.invoice_payee_address != payable.invoice_payee_address:
            captured["invoice_payee_address"] = invoice.invoice_payee_address
            differences.append("invoice_payee_address")

        linked = replace(
            invoice,
            invoice_number=payable.invoice_number,
            invoice_date=payable.invoice_date,
            due_date=payable.due_date,
            amount_units=payable.amount_units,
            currency=payable.currency,
            lines=payable.lines,
            purchase_invoice_id=purchase_invoice_id,
            purchase_order_ids=payable.purchase_order_ids,
            receipt_ids=payable.receipt_ids,
            discount_percent=payable.discount_percent,
            discount_deadline=payable.discount_deadline,
            payment_terms=payable.payment_terms,
            invoice_payee_address=payable.invoice_payee_address if adopt_payee else invoice.invoice_payee_address,
            # The captured document hashes and the untrusted payee field are retained: the
            # payable is the accounting record, but the capture stays comparable evidence.
            source_text_hash=invoice.source_text_hash,
            source_document_hash=invoice.source_document_hash,
            created_at=invoice.created_at,
        )
        try:
            self.store.update_invoice_record(
                linked,
                "ERP_PAYABLE_LINKED",
                {
                    "reviewer": reviewer,
                    "purchase_invoice_id": purchase_invoice_id,
                    "captured": captured,
                    "captured_amount_authoritative": False,
                    "adopted_fields": [
                        "invoice_number",
                        "invoice_date",
                        "due_date",
                        "amount_units",
                        "currency",
                        "lines",
                        "purchase_order_ids",
                        "receipt_ids",
                        *(["invoice_payee_address"] if adopt_payee else []),
                    ],
                    "differences": sorted(differences),
                    **({"corrects": list(evidence.corrects_invoice_ids)} if evidence.corrects_invoice_ids else {}),
                },
                unless_rejected=True,
                unless_payment=True,
            )
        except InvoiceMovedOn as exc:
            raise self._rejected_error() from exc
        except InvoiceHasPayment as exc:
            # It was paid while the bill was being read.
            raise self._linked_too_late() from exc
        except DuplicateInvoiceNumber as exc:
            raise WorkflowError(
                409,
                "duplicate_invoice_number",
                "There is already an invoice with this number from this supplier.",
            ) from exc
        # A rejection that arrives now is about the linked invoice, and the answer shows both.
        return self.evaluate(invoice_id, keep_rejection=True)

    @_refuse_on_replaced_attempt
    def submit_payment(
        self,
        invoice_id: str,
        *,
        authorization_identity: dict | None = None,
        authorization_session_hash: str | None = None,
        authorized_by: dict | None = None,
        review_hash: str | None = None,
        evidence_hash: str | None = None,
    ) -> dict[str, Any]:
        """Pay an invoice that passed its checks, or carry on with the payment it already has.

        The hashes name the result the payer looked at. A newer one is refused, unless a payment exists: that
        one was authorized before and is only finished here.
        """
        invoice = self._invoice_or_404(invoice_id)
        existing = self.store.get_payment(invoice_id)
        replaces = None
        if existing:
            if existing.get("state") != WorkflowState.FAILED.value:
                return self._resume_payment(invoice, existing)
            settled_after_all = self._check_failed_attempt_is_dead(invoice, existing)
            if settled_after_all is not None:
                return settled_after_all
            replaces = existing["payment_id"]
        if self.store.payments_stop() is not None:
            raise self._stopped_error()

        # Read before external evidence. The atomic authorization write checks this revision
        # so concurrent requests cannot spend two obligations against the same old balance.
        authorization_revision = self.store.payment_authorization_revision()
        position = self.store.review_position(invoice_id)
        if self.rejected(invoice_id):
            raise self._rejected_error()
        prior_decision = self.store.get_decision(invoice_id)
        prior_snapshot = self.store.get_evidence_snapshot(invoice_id)
        if not prior_decision or not prior_snapshot:
            raise WorkflowError(409, "evaluation_required", "Run the checks before you pay.")
        self._refuse_another_result(prior_decision, review_hash=review_hash, evidence_hash=evidence_hash)
        if prior_decision.get("action") != DecisionAction.PAY_NOW.value:
            raise WorkflowError(409, "payment_not_eligible", "This invoice cannot be paid now.")

        try:
            context = self._load_context(invoice)
            recommendation = self.agent.recommend(self._agent_context(invoice, context))
            approval_snapshot = self.store.get_approval(invoice_id)
            approval = self._active_approval(invoice_id, approval_snapshot)
            fresh_decision = self._decide(invoice, context, recommendation, approval)
        except WorkflowError:
            raise
        except Exception as exc:
            self._evaluation_failed(invoice_id, "PAYMENT_PRECHECK_FAILED", exc, position)
            raise WorkflowError(
                503,
                "prepayment_evidence_unavailable",
                "The last checks before the payment could not run. Nothing was paid.",
            ) from exc

        if prior_snapshot.get("source_invoice_hash") != invoice_fingerprint(invoice):
            concurrent = self._raced_payment(invoice, replaces)
            if concurrent is not None:
                return concurrent
            self._record_with_reviews(invoice, fresh_decision, context, position)
            raise WorkflowError(
                409,
                "invoice_changed_after_evaluation",
                "The invoice changed since its last check. Run the checks again.",
            )
        if prior_decision.get("evidence_hash") != fresh_decision.evidence_hash:
            # Another request may have authorized or settled this invoice, which changes the
            # treasury balance and therefore this decision's evidence. Resuming that payment
            # is correct; a second authorization is not.
            concurrent = self._raced_payment(invoice, replaces)
            if concurrent is not None:
                return concurrent
            self._record_with_reviews(invoice, fresh_decision, context, position)
            raise WorkflowError(
                409,
                "evidence_changed_after_evaluation",
                "Something changed since the last check. Look at the new result before you pay.",
            )
        if fresh_decision.action != DecisionAction.PAY_NOW:
            self._record_with_reviews(invoice, fresh_decision, context, position)
            raise WorkflowError(
                409, "payment_not_eligible", "The last checks before the payment failed. Nothing was paid."
            )

        supplier = context["accounting"].supplier
        if not supplier or not supplier.approved_wallet:
            raise WorkflowError(
                409,
                "trusted_payee_missing",
                "The supplier record has no valid wallet.",
            )
        amount = self.policy.converter.settlement_amount_usdc(invoice.amount_units, invoice.currency)
        if amount is None:
            raise WorkflowError(
                409, "unsupported_settlement_currency", "Only USDC-denominated invoices are enabled in this MVP."
            )
        payer = getattr(self.payment_provider, "wallet_address", None)
        guard = getattr(self.payment_provider, "guard_address", None)
        if not payer or not guard:
            raise WorkflowError(503, "payment_provider_not_configured", "No payment provider is set up.")
        if supplier.approved_wallet.lower() in self.own_addresses():
            # The provider refuses it too, but only after the authorization, which would leave the payment stuck.
            raise WorkflowError(
                409,
                "payee_is_own_address",
                "The supplier's wallet is this deployment's own paying wallet, payment guard or token address. "
                "Correct it in the accounting system, then evaluate the invoice again.",
            )
        # Said before a payment is authorized. After that it could only fail, and a person would have to retry it.
        refusal = self.contract_refusal(supplier.approved_wallet, amount)
        if refusal:
            # Another request may be paying this bill, and may be what used up the limit.
            concurrent = self._raced_payment(invoice, replaces)
            if concurrent is not None:
                return concurrent
            code, reason = CONTRACT_REFUSALS[refusal]
            raise WorkflowError(409, code, f"Nothing was paid. {reason}")
        # 32 bytes: the permit field and the guard's replay mapping are bytes32. A shorter id
        # would be implicitly padded by the ABI encoder, which hides a layout mistake.
        payment_id = "0x" + secrets.token_hex(32)
        permit = PaymentPermit(
            payer=payer,
            token=self.settings.network.usdc,
            recipient=supplier.approved_wallet,
            amount_units=amount,
            evidence_hash=fresh_decision.evidence_hash,
            payment_id=payment_id,
            expiry=int(time.time()) + self.settings.permit_lifetime_seconds,
            chain_id=self.settings.network.chain_id,
            guard_address=guard,
        )
        signature = self.signer.sign(permit)
        payment = {
            "payment_id": payment_id,
            "invoice_id": invoice.id,
            "state": WorkflowState.AUTHORIZED.value,
            "idempotency_key": str(uuid.uuid4()),
            "payment_idempotency_key": str(uuid.uuid4()),
            "permit": permit.to_dict(),
            "signature": signature,
            "provider_transaction_id": None,
            "provider_stage": None,
            "transaction_hash": None,
            "confirmation_status": "NOT_SUBMITTED",
            "fee_units": None,
            "erp_entry_id": None,
            "erp_fee_status": None,
            "erp_fee_entry_id": None,
            "erp_attempts": 0,
            "erp_next_attempt_at": None,
            "erp_status": "PENDING",
            "decision_evidence_hash": fresh_decision.evidence_hash,
            "authorized_at": utcnow().isoformat(),
            # Payments a reviewer accepted do not count towards the limits on a supplier and a day.
            "reviewed": bool((given := self._reviews(invoice, fresh_decision.to_dict())).records and given.complete),
            # Who or what authorized this payment: the signed-in person, the credential mode, the
            # worker, or the operator who ran the command. Recorded on the payment and its event.
            "authorized_by": (
                {"kind": "oidc", **authorization_identity}
                if authorization_identity
                else authorized_by or {"kind": "unattributed"}
            ),
        }
        try:
            payment, created = self.store.create_payment(
                invoice_id,
                payment,
                expected_revision=authorization_revision,
                expected_invoice_hash=invoice_fingerprint(invoice),
                expected_approval=approval_snapshot,
                expected_reviewers=[
                    item["reviewer_identity"] for item in (approval or []) if item.get("reviewer_identity")
                ],
                expected_requester=authorization_identity,
                expected_session_hash=authorization_session_hash,
                replaces_failed_payment_id=replaces,
            )
        except PaymentsStopped as exc:
            raise self._stopped_error() from exc
        except Exception as exc:
            raise WorkflowError(
                409,
                "payment_authorization_conflict",
                "Treasury or invoice authorization changed, or another settlement is pending; reconcile and evaluate again.",
            ) from exc
        if not created:
            return self._resume_payment(invoice, payment)
        self._update_payment(
            invoice_id,
            payment,
            {"confirmation_status": "SUBMITTING"},
            WorkflowState.SUBMITTED.value,
            "PAYMENT_SUBMITTED",
            {"payment_id": payment_id},
        )
        return self._send_existing_permit(invoice, self.store.get_payment(invoice_id) or payment, first=True)

    @_refuse_on_replaced_attempt
    def reconcile_payment(self, invoice_id: str) -> dict[str, Any]:
        """Find out what became of the invoice's existing payment. Never authorizes a new one.

        Resuming may resend the existing permit when the provider and the guard show it unused and
        unexpired, exactly as before; it never signs a new permit. A failed payment is returned as it
        is: a new attempt is a decision for POST /payment, not a side effect of checking status.
        """
        invoice = self._invoice_or_404(invoice_id)
        payment = self.store.get_payment(invoice_id)
        if payment is None:
            raise WorkflowError(409, "no_payment_to_reconcile", "This invoice has no payment.")
        if payment.get("state") == WorkflowState.FAILED.value:
            return self.get_invoice(invoice_id)
        return self._resume_payment(invoice, payment)

    def _update_payment(
        self,
        invoice_id: str,
        payment: dict,
        updates: dict,
        state: str,
        event_type: str,
        payload: dict | None = None,
        *,
        unchanged_since: dict | None = None,
    ) -> None:
        """Write to the invoice's payment only while it is still the attempt this answer is about.

        Answers from the provider can arrive late. A failed attempt can be replaced in the meantime,
        and an answer about the old one must never land on the new one. Any answer also ends the claim
        that the payment is withheld, unless the caller repeats it.
        """
        updates = {"withheld_reason": None, **updates}
        self.store.update_payment(
            invoice_id,
            updates,
            state,
            event_type,
            payload,
            expected_payment_id=payment["payment_id"],
            unchanged_since=unchanged_since,
            keep_settled=True,
        )

    def _raced_payment(self, invoice: InvoiceRecord, replaces: str | None = None) -> dict[str, Any] | None:
        """Resume a payment another request created while this one was evaluating."""
        raced = self.store.get_payment(invoice.id)
        if not raced or raced.get("payment_id") == replaces:
            return None
        return self._resume_payment(invoice, raced)

    def _check_failed_attempt_is_dead(self, invoice: InvoiceRecord, failed: dict) -> dict[str, Any] | None:
        """Refuse a new attempt while the failed permit could still settle; resume it if it did.

        Returns the invoice when the provider says the "failed" permit settled after all, so the
        caller confirms that one instead of authorizing a second payment. Returns None when the old
        permit is expired past the margin and the provider reports it failed or unused.
        """
        expiry = int(failed["permit"]["expiry"])
        clear_at = expiry + self.settings.permit_expiry_margin_seconds
        if int(time.time()) < clear_at:
            raise WorkflowError(
                409,
                "failed_permit_still_valid",
                "The failed attempt's permit has not expired yet; a new attempt is possible after "
                f"{datetime.fromtimestamp(clear_at).astimezone().isoformat(timespec='seconds')}.",
            )
        try:
            expired = self._expired_on_chain(expiry)
            inspected = self.payment_provider.inspect_payment(failed)
        except Exception as exc:
            raise WorkflowError(
                503,
                "provider_unavailable",
                "The provider could not confirm the failed attempt is unused; nothing was authorized.",
            ) from exc
        if inspected.status == PaymentStatus.CONFIRMED and inspected.transaction_hash:
            try:
                return self._confirm_and_writeback(invoice, failed, inspected)
            except PaymentAlreadySettled:
                raise
            except PaymentAttemptChanged as exc:
                raise WorkflowError(
                    409, "payment_attempt_changed", "Someone else changed this payment. Reload the page."
                ) from exc
        if inspected.status in {PaymentStatus.FAILED, PaymentStatus.NOT_FOUND}:
            if not expired:
                raise WorkflowError(409, "failed_permit_still_valid", CLOCK_AHEAD)
            return None
        # The provider cannot say the old permit is dead. Rewriting the row as uncertain would put it
        # back among the unresolved authorizations and stop every other payment, so the failure stays
        # as recorded and only this retry is refused.
        raise WorkflowError(
            409,
            "failed_attempt_unresolved",
            f"The provider reports the failed attempt as {inspected.status.value}; no new attempt was authorized. Try again later.",
        )

    def _expired_on_chain(self, expiry: int) -> bool:
        """Whether the contract refuses the permit from now on. It goes by the time of the block, not by our clock.

        With the same margin as for our clock, because the next question can go to a node that is a few blocks behind.
        """
        chain_time = getattr(self.payment_provider, "chain_time", None)
        return chain_time is None or chain_time() >= expiry + self.settings.permit_expiry_margin_seconds

    def _resume_payment(self, invoice: InvoiceRecord, payment: dict) -> dict[str, Any]:
        state = payment.get("state")
        if state in {WorkflowState.ERP_RECORDED.value, WorkflowState.CONFIRMED.value, WorkflowState.ERP_PENDING.value}:
            return self.get_invoice(invoice.id)
        if state == WorkflowState.FAILED.value:
            return self.get_invoice(invoice.id)
        try:
            # Asked first: a permit that is unused after its expiry on the blockchain stays unused.
            expired = self._expired_on_chain(int(payment["permit"]["expiry"]))
            inspected = self.payment_provider.inspect_payment(payment)
        except Exception as exc:
            self._update_payment(
                invoice.id,
                payment,
                # No answer came, so whatever withheld the payment still does.
                {"confirmation_status": "UNAVAILABLE", "withheld_reason": payment.get("withheld_reason")},
                WorkflowState.NEEDS_RECONCILIATION.value,
                "PAYMENT_RECONCILIATION_UNAVAILABLE",
                {"error_type": type(exc).__name__},
            )
            return self.get_invoice(invoice.id)
        if inspected.status == PaymentStatus.CONFIRMED:
            if not inspected.transaction_hash:
                self._update_payment(
                    invoice.id,
                    payment,
                    {"confirmation_status": "HASH_MISSING"},
                    WorkflowState.NEEDS_RECONCILIATION.value,
                    "PAYMENT_CONFIRMATION_HASH_MISSING",
                    {},
                )
                return self.get_invoice(invoice.id)
            return self._confirm_and_writeback(invoice, payment, inspected)
        if inspected.status == PaymentStatus.PENDING:
            self._update_payment(
                invoice.id,
                payment,
                self._submission_updates(inspected, payment),
                WorkflowState.SUBMITTED.value,
                "PAYMENT_CONFIRMATION_PENDING",
                {"provider_transaction_id": inspected.provider_transaction_id},
            )
            return self.get_invoice(invoice.id)
        if inspected.status == PaymentStatus.FAILED:
            self._update_payment(
                invoice.id,
                payment,
                self._submission_updates(inspected, payment) | {"confirmation_status": "FAILED"},
                WorkflowState.FAILED.value,
                "PAYMENT_FAILED",
                {"failure_code": inspected.failure_code},
            )
            self._payment_failed(invoice)
            return self.get_invoice(invoice.id)
        if inspected.status == PaymentStatus.UNCERTAIN:
            self._update_payment(
                invoice.id,
                payment,
                self._submission_updates(inspected, payment),
                WorkflowState.NEEDS_RECONCILIATION.value,
                "PAYMENT_RESULT_UNCERTAIN",
                {"failure_code": inspected.failure_code},
            )
            return self.get_invoice(invoice.id)
        # NOT_FOUND is safe to retry only because inspect_payment checked provider and/or
        # on-chain payment-ID state. The adapter also checks the guard before broadcasting.
        expiry = int(payment["permit"]["expiry"])
        now = int(time.time())
        withheld = payment.get("withheld_reason")
        if expired and expiry + self.settings.permit_expiry_margin_seconds <= now:
            # The guard rejects a permit once block time reaches its expiry, and the provider just
            # reported it unused, so it can never settle. Closing it as failed releases the queue,
            # which waits on unresolved authorizations, and lets a person authorize a new attempt.
            known = withheld and withheld != WITHHELD_CHECK_UNAVAILABLE
            try:
                self.store.update_payment(
                    invoice.id,
                    {"confirmation_status": "FAILED", "failure_code": withheld if known else "PERMIT_EXPIRED_UNUSED"},
                    WorkflowState.FAILED.value,
                    "EXPIRED_PERMIT_CLOSED",
                    {"expiry": expiry},
                    unchanged_since=payment,
                )
            except PaymentAttemptChanged:
                return self.get_invoice(invoice.id)
            if payment.get("needs_evaluation"):
                # Nothing evaluated the invoice while its payment was live, so what stopped the payment is
                # not on record yet. The marker stays until that succeeds, and the worker retries it.
                with contextlib.suppress(WorkflowError):
                    self.recheck_case(invoice.id)
            return self.get_invoice(invoice.id)
        if expiry <= now:
            # Expired, but clocks drift: it may still be settling. Ask again after the margin.
            self._update_payment(
                invoice.id,
                payment,
                {
                    "confirmation_status": "UNCERTAIN",
                    "failure_code": withheld or "PERMIT_EXPIRY_MARGIN",
                    "withheld_reason": withheld,
                },
                WorkflowState.NEEDS_RECONCILIATION.value,
                "EXPIRED_PERMIT_AWAITING_MARGIN",
                {"expiry": expiry},
            )
            return self.get_invoice(invoice.id)
        if payment.get("confirmation_status") == "SUBMITTING":
            age = self.store.payment_age_seconds(invoice.id)
            if age is not None and age < SENDING_SECONDS:
                # Another request is sending it right now, usually a second click. Two at once would only pay gas twice.
                return self.get_invoice(invoice.id)
        withhold = self._reason_to_withhold(invoice, payment)
        reviewed_as = self.store.review_position(invoice.id)
        if self.rejected(invoice.id):
            # Asked last, because the checks take a few requests and a reviewer can decide while they run.
            withhold = WITHHELD_REJECTED
        elif withhold is None and not self._may_send():
            withhold = WITHHELD_STOPPED
        elif withhold == WITHHELD_CHECK_UNAVAILABLE and payment.get("withheld_reason") not in {
            WITHHELD_REJECTED,
            WITHHELD_STOPPED,
        }:
            # An outage takes back nothing that an earlier check found.
            withhold = payment.get("withheld_reason") or withhold
        decisions = int(payment.get("resume_decisions") or 0) + 1
        try:
            if withhold is not None:
                # The permit stays valid until it expires, so the attempt stays unresolved, and the
                # expiry branch above closes it.
                self.store.update_payment(
                    invoice.id,
                    {
                        "confirmation_status": "UNCERTAIN",
                        "failure_code": withhold,
                        "withheld_reason": withhold,
                        "needs_evaluation": True,
                        "resume_decisions": decisions,
                    },
                    WorkflowState.NEEDS_RECONCILIATION.value,
                    "PERMIT_WITHHELD",
                    {"expiry": expiry, "reason": withhold},
                    unchanged_since=payment,
                )
                return self.get_invoice(invoice.id)
            # Recorded before it is sent, so that a process that stops in between leaves no reason behind.
            self.store.update_payment(
                invoice.id,
                {
                    "confirmation_status": "SUBMITTING",
                    "failure_code": None,
                    "withheld_reason": None,
                    "needs_evaluation": False,
                    "resume_decisions": decisions,
                },
                payment["state"],
                "PERMIT_RESEND_STARTED",
                {"expiry": expiry},
                unchanged_since=payment,
                reviewed_as=reviewed_as,
            )
        except PaymentAttemptChanged:
            # The check took a few requests. Another one moved the payment on, so its answer stands.
            return self.get_invoice(invoice.id)
        return self._send_existing_permit(invoice, self.store.get_payment(invoice.id) or payment)

    def _reason_to_withhold(self, invoice: InvoiceRecord, payment: dict) -> str | None:
        """Why an unsent payment may not go out now, or None when the policy still allows it.

        Nothing evaluates an invoice while its payment is live, so the stored decision cannot answer. The
        policy is asked rather than the screening result, because it knows whether an accepted match is
        still the same match, and what an unclear or missing result means in this deployment. Evidence
        that cannot be read withholds the payment, as it does for a new one.
        """
        try:
            context = self._load_context(invoice)
            # The recommendation only chooses between actions; the checks do not depend on it.
            neutral = AgentRecommendation(DecisionAction.ESCALATE.value, "Screening before a resend.", ())
            # Without its reserve waiver the approval is bound to what the reviewer judged, not to the exact
            # balance, which the attempt itself may have changed by paying for gas.
            approvals = [
                {**item, "acknowledged_checks": [c for c in item["acknowledged_checks"] if c != "cash_reserve"]}
                for item in self._active_approval(invoice.id) or []
            ]
            decision = self._decide(invoice, context, neutral, approvals)
        except Exception:
            return WITHHELD_CHECK_UNAVAILABLE
        all_failed = {check.code for check in decision.checks if not check.passed}
        failed = all_failed - NOT_ASKED_BEFORE_A_RESEND
        unclear = context["screening"].status != ScreeningStatus.CLEAR
        # An unclear result can be handled by lower automatic limits instead of a reviewer.
        lower_week_limit = self._screening_handled_by_limit(context["screening"])
        if (
            failed & set(SCREENING_CHECK_CODES.values())
            or (unclear and "amount_limit" in failed)
            or (lower_week_limit and "supplier_week_limit" in all_failed)
        ):
            unavailable = context["screening"].status == ScreeningStatus.UNAVAILABLE
            return WITHHELD_CHECK_UNAVAILABLE if unavailable else WITHHELD_SCREENING
        # These follow from a new wallet: the record changed, and the invoice still names the old address.
        # Anything else is a reason of its own, and a wallet change must not hide it.
        if failed - {"supplier_wallet_changed", "supplier_record_changed", "payee_mismatch"}:
            return WITHHELD_CHECKS_FAILED
        supplier = context["accounting"].supplier
        wallet = supplier.approved_wallet if supplier else None
        if wallet and wallet.lower() != payment["permit"]["recipient"].lower():
            # The checks are about the supplier's wallet now, and the permit pays the old one.
            return WITHHELD_WALLET_CHANGED
        return WITHHELD_CHECKS_FAILED if failed or not wallet else None

    @staticmethod
    def _stopped_error() -> WorkflowError:
        return WorkflowError(
            409, "payments_stopped", "All payments are stopped. An approver can allow them again under Setup."
        )

    def contract_refusal(self, recipient: str, units: int, seen: dict[str, Any] | None = None) -> str | None:
        """Why the payment contract would not pay this amount now, as a key of CONTRACT_REFUSALS, or None."""
        ask = getattr(self.payment_provider, "contract_refusal", None)
        return ask(recipient, units, seen) if ask else None

    def _may_send(self) -> bool:
        return self.store.payments_stop() is None

    def stop_payments(self, actor: dict[str, Any]) -> int:
        """Stop all payments, whoever sends them. Returns how many had already started."""
        try:
            return self.store.stop_payments(actor)
        except ReviewerRevoked as exc:
            raise WorkflowError(403, "reviewer_revoked", "Your access was removed. Nothing was changed.") from exc

    def allow_payments(self, actor: dict[str, Any]) -> dict[str, Any] | None:
        """Agree to allow payments again. Returns the stop if a second person still has to agree."""
        try:
            return self.store.allow_payments(
                actor,
                needed=self.approvals_to_allow_payments(),
                same_person=lambda one, other: reviewer_key(one) == reviewer_key(other),
                still_counts=self._has_approver_role,
            )
        except SamePersonAgain as exc:
            raise WorkflowError(
                409, "second_approver_needed", "You already agreed to this. A second person has to agree too."
            ) from exc
        except ReviewerRevoked as exc:
            raise WorkflowError(403, "reviewer_revoked", "Your access was removed. Nothing was changed.") from exc

    def approvals_to_allow_payments(self) -> int:
        """A stop covers payments of every size, so the second approver rule applies whatever its amount is."""
        return 1 if self.settings.second_approver_from_units is None else 2

    def _hold_while_stopped(
        self, invoice: InvoiceRecord, payment: dict, result: PaymentSubmission | None = None
    ) -> dict[str, Any]:
        """Keep an authorized payment that was not sent. It is checked again, and sent or closed, later."""
        current = self.store.get_payment(invoice.id)
        if (
            current is None
            or current["payment_id"] != payment["payment_id"]
            or current["state"]
            not in {
                WorkflowState.AUTHORIZED.value,
                WorkflowState.SUBMITTED.value,
                WorkflowState.NEEDS_RECONCILIATION.value,
            }
            or current.get("provider_stage") not in {None, "approve_reset", "approve"}
        ):
            # Another request with the same permit was faster. What it recorded stands.
            return self.get_invoice(invoice.id)
        with contextlib.suppress(PaymentAttemptChanged):
            self.store.update_payment(
                invoice.id,
                {
                    # The operation on record stays. In payments from before PaymentVault it can be the allowance.
                    **(_merged_fee(current, result) if result else {}),
                    "confirmation_status": "UNCERTAIN",
                    "failure_code": WITHHELD_STOPPED,
                    "withheld_reason": WITHHELD_STOPPED,
                    "needs_evaluation": True,
                },
                WorkflowState.NEEDS_RECONCILIATION.value,
                "PERMIT_WITHHELD",
                {"expiry": int(payment["permit"]["expiry"]), "reason": WITHHELD_STOPPED},
                unchanged_since=current,
            )
        return self.get_invoice(invoice.id)

    def _send_existing_permit(self, invoice: InvoiceRecord, payment: dict, *, first: bool = False) -> dict[str, Any]:
        """Send the permit and record the answer. `first` says that nothing was sent with this permit before."""
        sent = False

        def record_transaction(stage: str, provider_tx_id: str) -> None:
            nonlocal sent
            sent = True
            self._update_payment(
                invoice.id,
                payment,
                {
                    "provider_transaction_id": provider_tx_id,
                    "provider_stage": stage,
                    "confirmation_status": f"{stage.upper()}_SUBMITTED",
                },
                WorkflowState.SUBMITTED.value,
                "PAYMENT_OPERATION_SUBMITTED",
                {"stage": stage, "provider_transaction_id": provider_tx_id},
            )

        def overtaken() -> tuple[type[Exception], ...]:
            """What a request that sent nothing ignores: another one moved the payment on, and its answer stands."""
            return () if sent else (PaymentAttemptChanged,)

        if not self._may_send():
            return self._hold_while_stopped(invoice, payment)
        try:
            result = self.payment_provider.submit_authorized(
                payment, on_transaction=record_transaction, may_send=self._may_send
            )
        except Exception as exc:
            # Failed means that no money can have moved. Once a request for this permit may have left, an error proves
            # nothing: the payment stays open until the provider or the blockchain names its outcome.
            uncertain = sent or not first or getattr(exc, "uncertain", True)
            state = WorkflowState.NEEDS_RECONCILIATION if uncertain else WorkflowState.FAILED
            with contextlib.suppress(*overtaken()):
                self._update_payment(
                    invoice.id,
                    payment,
                    {
                        "confirmation_status": "UNCERTAIN" if state == WorkflowState.NEEDS_RECONCILIATION else "FAILED",
                        "failure_code": getattr(exc, "code", type(exc).__name__),
                    },
                    state.value,
                    "PAYMENT_SUBMISSION_ERROR",
                    {"error_type": type(exc).__name__, "uncertain": state == WorkflowState.NEEDS_RECONCILIATION},
                    unchanged_since=None if sent else payment,
                )
            return self.get_invoice(invoice.id)
        if result.status == PaymentStatus.NOT_FOUND and result.failure_code == PAYMENTS_STOPPED:
            return self._hold_while_stopped(invoice, payment, result)
        if result.status == PaymentStatus.CONFIRMED:
            if not result.transaction_hash:
                self._update_payment(
                    invoice.id,
                    payment,
                    self._submission_updates(result, payment) | {"confirmation_status": "HASH_MISSING"},
                    WorkflowState.NEEDS_RECONCILIATION.value,
                    "PAYMENT_CONFIRMATION_HASH_MISSING",
                    {},
                )
                return self.get_invoice(invoice.id)
            return self._confirm_and_writeback(invoice, payment, result)
        if result.status == PaymentStatus.PENDING:
            self._update_payment(
                invoice.id,
                payment,
                self._submission_updates(result, payment) | {"confirmation_status": "PENDING"},
                WorkflowState.SUBMITTED.value,
                "PAYMENT_CONFIRMATION_PENDING",
                {"provider_transaction_id": result.provider_transaction_id},
            )
        elif result.status == PaymentStatus.FAILED and (sent or first):
            with contextlib.suppress(*overtaken()):
                self._update_payment(
                    invoice.id,
                    payment,
                    self._submission_updates(result, payment) | {"confirmation_status": "FAILED"},
                    WorkflowState.FAILED.value,
                    "PAYMENT_FAILED",
                    {"failure_code": result.failure_code},
                    unchanged_since=None if sent else payment,
                )
                self._payment_failed(invoice)
        else:
            # Also a refusal to send the permit again. The first transaction with it may still be waiting for its
            # block, so the payment stays open until it is found, or until the permit has expired unused.
            with contextlib.suppress(*overtaken()):
                self._update_payment(
                    invoice.id,
                    payment,
                    self._submission_updates(result, payment) | {"confirmation_status": "UNCERTAIN"},
                    WorkflowState.NEEDS_RECONCILIATION.value,
                    "PAYMENT_RESULT_UNCERTAIN",
                    {"failure_code": result.failure_code},
                    unchanged_since=None if sent else payment,
                )
        return self.get_invoice(invoice.id)

    def _confirm_and_writeback(
        self, invoice: InvoiceRecord, payment: dict, result: PaymentSubmission
    ) -> dict[str, Any]:
        settled_at = self._settled_at(str(result.transaction_hash))
        self._update_payment(
            invoice.id,
            payment,
            self._submission_updates(result, payment)
            | {"confirmation_status": "CONFIRMED", "settled_at": settled_at.isoformat(), "erp_status": "PENDING"},
            WorkflowState.CONFIRMED.value,
            "PAYMENT_CONFIRMED",
            {"transaction_hash": result.transaction_hash, "payment_id": payment["payment_id"]},
        )
        confirmed_payment = self.store.get_payment(invoice.id) or payment
        self._record_erp(invoice, confirmed_payment)
        return self.get_invoice(invoice.id)

    def _settled_at(self, transaction_hash: str, otherwise: datetime | None = None) -> datetime:
        """When the transaction happened, by the blockchain's clock: the books are dated by it.

        The app can notice a payment days later. If the block cannot be read, `otherwise` or the time now has to do.
        """
        now = utcnow()
        read = getattr(self.payment_provider, "settled_at", None)
        try:
            moved = read(transaction_hash) if read is not None else None
        except Exception:  # The money moved. Nothing here may keep that from being recorded.
            moved = None
        return min(moved or otherwise or now, now)

    @_refuse_on_replaced_attempt
    def retry_erp_writeback(self, invoice_id: str) -> dict[str, Any]:
        invoice = self._invoice_or_404(invoice_id)
        payment = self.store.get_payment(invoice_id)
        if not payment or payment.get("confirmation_status") != "CONFIRMED" or not payment.get("transaction_hash"):
            raise WorkflowError(
                409, "settlement_not_confirmed", "ERPNext writeback is allowed only after Arc settlement is confirmed."
            )
        if payment.get("state") == WorkflowState.ERP_RECORDED.value:
            return self.get_invoice(invoice_id)
        outcome = self._record_erp(invoice, payment)
        if outcome == "IN_PROGRESS":
            raise WorkflowError(
                409,
                "erp_writeback_in_progress",
                "An ERPNext writeback is already in flight for this payment; retry after the lease expires.",
            )
        return self.get_invoice(invoice_id)

    @_refuse_on_replaced_attempt
    def booked_by_hand(self, invoice_id: str, entry_id: str) -> dict[str, Any]:
        """Take a person's word that they booked a payment the app must not book, then book what is left of it.

        The entry is not looked up. What is left is the network fee, which does not depend on the bill.
        """
        invoice = self._invoice_or_404(invoice_id)
        payment = self.store.get_payment(invoice_id)
        if (
            not payment
            or payment.get("confirmation_status") != "CONFIRMED"
            or payment.get("erp_entry_id")
            or payment.get("erp_error_code") not in BOOKING_MISMATCHES
            or not self._booking_mismatch(invoice, payment)
        ):
            raise WorkflowError(409, "nothing_to_book_by_hand", "This invoice has no payment to book by hand.")
        self._update_payment(
            invoice_id,
            payment,
            {"erp_status": "PENDING", "erp_error_code": None, "erp_blocked": None, "erp_entry_id": entry_id},
            WorkflowState.ERP_PENDING.value,
            "ERP_BOOKED_BY_HAND",
            {"payment_entry_id": entry_id, "error_code": payment["erp_error_code"]},
            unchanged_since=payment,
        )
        return self.retry_erp_writeback(invoice_id)

    def _reread_settlement_fee(self, invoice: InvoiceRecord, payment: dict) -> dict[str, Any] | None:
        """Ask the provider for a network fee it could not name when the payment settled.

        A provider often cannot report the fee while the transfer is still being indexed. The record
        is written with no fee, the writeback has nothing to book, and the payment would sit
        unrecorded for good, because retrying asks the same unanswerable question. Asking the
        provider again is all this does.

        It changes no amount, destination or confirmation, and a provider that still has no answer
        leaves the record exactly as it was, so the caller can go on deciding what that means.
        """
        if not payment.get("transaction_hash"):
            return None
        try:
            submission = self.payment_provider.inspect_payment(payment)
        except Exception:
            # The provider is the thing that failed. That is not a reason to change the record.
            return None
        if submission.fee_units is None:
            return None
        # Merge rather than replace: the re-read answers only for the settlement operation, and the
        # allowance operations that preceded it were already measured. Overwriting would drop them
        # and understate the cost this deployment absorbed.
        breakdown = dict(payment.get("fee_breakdown") or {})
        breakdown["guard"] = int(submission.fee_units)
        total = sum(breakdown.values())
        self._update_payment(
            invoice.id,
            payment,
            {"fee_units": total, "fee_breakdown": breakdown},
            payment.get("state") or WorkflowState.ERP_PENDING.value,
            "SETTLEMENT_FEE_REREAD",
            {"transaction_hash": payment.get("transaction_hash"), "fee_units": total, "fee_breakdown": breakdown},
        )
        return self.store.get_payment(invoice.id)

    def _record_erp(self, invoice: InvoiceRecord, payment: dict) -> str:
        """Write the settlement into the accounting system: the payment, then the fee we absorbed.

        Two documents, one writeback. The Payment Entry carries exactly the supplier's amount, and the
        network fee is a separate expense entry keyed to the same transaction. If the second write
        fails, the first is remembered, so a retry books only what is missing rather than resubmitting
        the payment.
        """
        requires_fee = bool(getattr(self.accounting, "requires_measured_fee", False))
        if requires_fee and payment.get("fee_units") is None:
            # Before concluding the fee is unknowable, ask once more. This is the only thing that can
            # move a payment disabled for a missing fee, and without it no retry ever can.
            payment = self._reread_settlement_fee(invoice, payment) or payment
        fee_units = int(payment.get("fee_units") or 0)
        fee_outstanding = fee_units > 0 and payment.get("erp_fee_status") != "RECORDED"
        fee_unknown = requires_fee and payment.get("fee_units") is None
        if payment.get("erp_entry_id") and not fee_outstanding and not fee_unknown:
            self._update_payment(
                invoice.id,
                payment,
                {"erp_status": "RECORDED", "erp_claimed_at": None},
                WorkflowState.ERP_RECORDED.value,
                "ERP_WRITEBACK_ALREADY_RECORDED",
                {"payment_entry_id": payment["erp_entry_id"]},
            )
            return "ALREADY_RECORDED"
        mismatch = None if payment.get("erp_entry_id") else self._booking_mismatch(invoice, payment)
        if mismatch:
            # Trying again changes nothing, so the worker leaves it and a person finds it under Needs attention.
            code, reason = mismatch
            self._update_payment(
                invoice.id,
                payment,
                {"erp_status": "DISABLED", "erp_error_code": code, "erp_blocked": True},
                WorkflowState.ERP_PENDING.value,
                "ERP_WRITEBACK_DISABLED",
                {"reason": reason, "error_code": code},
            )
            return "DISABLED"
        # Plug-in code, run after the money moved: a connector that raises here records a writeback
        # failure to retry, and one without the method is treated as ready.
        check = getattr(self.accounting, "writeback_blocker", None)
        try:
            blocker = check() if check is not None else None
        except Exception as exc:
            # This call has not taken the writeback claim yet, so it must not release one another
            # writer holds.
            return self._record_erp_failure(invoice, payment, exc, "erp_status", release_claim=False)
        if blocker:
            # Configuration, not a passing condition: the worker skips a blocked payment until a person
            # retries it, so a blocker is recorded once instead of on every pass.
            self._update_payment(
                invoice.id,
                payment,
                {"erp_status": "DISABLED", "erp_error_code": blocker, "erp_blocked": True},
                WorkflowState.ERP_PENDING.value,
                "ERP_WRITEBACK_DISABLED",
                {"reason": blocker},
            )
            return "DISABLED"
        if payment.get("erp_blocked") or (
            payment.get("erp_status") == "DISABLED"
            and payment.get("erp_error_code") in {"ACCOUNTING_MAPPING_INCOMPLETE"}
        ):
            # The blocker cleared. Drop the mark and its code before anything else is written, so a
            # passing failure from here on is retried by the worker like any other.
            self._update_payment(
                invoice.id,
                payment,
                {"erp_blocked": None, "erp_error_code": None, "erp_status": "PENDING"},
                payment.get("state") or WorkflowState.ERP_PENDING.value,
                "ERP_WRITEBACK_UNBLOCKED",
                {},
            )
            payment = self.store.get_payment(invoice.id) or payment
        if fee_unknown:
            # A fee the provider cannot name is a deferral, not a failure. Back off like a failed
            # writeback rather than re-reading the provider on every pass and writing an event each
            # time, and leave it retryable so the payment is not stranded in the ledger's debt.
            attempts = int(payment.get("erp_attempts") or 0)
            self._update_payment(
                invoice.id,
                payment,
                {
                    "erp_status": "DISABLED",
                    "erp_error_code": "NETWORK_FEE_UNAVAILABLE",
                    "erp_attempts": attempts + 1,
                    "erp_next_attempt_at": self._next_writeback_attempt(attempts + 1),
                    "erp_claimed_at": None,
                },
                WorkflowState.ERP_PENDING.value,
                "ERP_WRITEBACK_DISABLED",
                {"reason": "confirmed network fee was not returned by provider", "attempts": attempts + 1},
            )
            return "DISABLED"
        if not self.store.claim_erp_writeback(invoice.id, lease_seconds=self.settings.writeback_lease_seconds):
            return "IN_PROGRESS"
        settlement = Settlement(
            payment_id=payment["payment_id"],
            transaction_hash=payment["transaction_hash"],
            chain_id=int(payment["permit"]["chain_id"]),
            amount_units=int(payment["permit"]["amount_units"]),
            fee_units=fee_units,
            settled_on=local_day(payment.get("settled_at")),
            settled_at=recorded_moment(payment.get("settled_at")),
            simulated=is_simulated(payment),
        )

        payment_entry_id = payment.get("erp_entry_id")
        already_existed = False
        if not payment_entry_id:
            try:
                result = self.accounting.record_payment(invoice, settlement)
            except Exception as exc:
                return self._record_erp_failure(invoice, payment, exc, "erp_status")
            payment_entry_id = result.payment_entry_id
            already_existed = result.already_existed

        fee_entry_id = payment.get("erp_fee_entry_id")
        if fee_outstanding:
            try:
                fee_result = self.accounting.record_fee(invoice, settlement)
            except Exception as exc:
                # The payment is in the ledger; only the fee expense is missing. Record the payment
                # entry so the retry cannot book it twice, and leave the invoice short of ERP_RECORDED.
                uncertain = bool(getattr(exc, "uncertain", False))
                attempts = int(payment.get("erp_attempts") or 0)
                updates = {
                    "erp_status": "RECORDED",
                    "erp_entry_id": payment_entry_id,
                    "erp_claimed_at": None,
                    "erp_fee_status": "UNKNOWN" if uncertain else "FAILED",
                    "erp_fee_error_code": str(
                        getattr(exc, "status_code", None) or getattr(exc, "code", None) or type(exc).__name__
                    ),
                }
                if uncertain:
                    updates["erp_next_attempt_at"] = (
                        utcnow() + timedelta(seconds=self.settings.writeback_lease_seconds)
                    ).isoformat()
                else:
                    updates["erp_attempts"] = attempts + 1
                    updates["erp_next_attempt_at"] = self._next_writeback_attempt(attempts + 1)
                self._update_payment(
                    invoice.id,
                    payment,
                    updates,
                    WorkflowState.ERP_PENDING.value,
                    "ERP_FEE_EXPENSE_FAILED",
                    {
                        "payment_entry_id": payment_entry_id,
                        "error_type": type(exc).__name__,
                        "attempts": updates.get("erp_attempts", attempts),
                        "next_attempt_at": updates.get("erp_next_attempt_at"),
                    },
                )
                return "FEE_FAILED"
            fee_entry_id = fee_result.payment_entry_id if fee_result else None

        updates = {
            "erp_status": "RECORDED",
            "erp_blocked": None,
            "erp_entry_id": payment_entry_id,
            "erp_claimed_at": None,
            "erp_fee_status": "RECORDED" if fee_units > 0 else "NOT_APPLICABLE",
            "erp_fee_entry_id": fee_entry_id,
            "erp_attempts": 0,
            "erp_next_attempt_at": None,
        }
        self._update_payment(
            invoice.id,
            payment,
            updates,
            WorkflowState.ERP_RECORDED.value,
            "ERP_WRITEBACK_RECORDED",
            {
                "payment_entry_id": payment_entry_id,
                "already_existed": already_existed,
                "fee_entry_id": fee_entry_id,
                "fee_units": fee_units,
            },
        )
        return "RECORDED"

    def book_failed_fee(self, failed: dict) -> str:
        """Book the network fee of a transaction that failed. The supplier got nothing, but it cost gas.

        `failed` is a row of `due_failed_fees`. A connector that refuses does not raise here: the payment is over,
        and the worker tries again.
        """
        tx_hash, payment = failed["transaction_hash"], failed["payment"]
        invoice = self.store.get_invoice(failed["invoice_id"])
        try:
            check = getattr(self.accounting, "writeback_blocker", None)
            if invoice is None or (check is not None and check()):
                return "DISABLED"
        except Exception:
            return "FAILED"
        if not self.store.claim_failed_fee(tx_hash, lease_seconds=self.settings.writeback_lease_seconds):
            return "IN_PROGRESS"
        tried = int(failed["attempts"]) + 1
        again = {"attempts": tried, "next_attempt_at": self._next_writeback_attempt(tried)}
        fee_units = failed["fee_units"]
        if fee_units is None:
            fee_units = self._failed_fee(payment)
            if fee_units is None:
                self.store.update_failed_fee(tx_hash, again)
                return "FEE_UNKNOWN"
            self.store.learn_failed_fee(tx_hash, fee_units)
        failed_at = self._settled_at(tx_hash, otherwise=recorded_moment(payment.get("authorized_at")))
        settlement = Settlement(
            payment_id=payment["payment_id"],
            transaction_hash=tx_hash,
            chain_id=int(payment["permit"]["chain_id"]),
            amount_units=0,
            fee_units=fee_units,
            settled_on=local_day(failed_at.isoformat()),
            settled_at=failed_at,
            simulated=is_simulated(payment),
        )
        try:
            entry = self.accounting.record_fee(invoice, settlement) if fee_units else None
        except Exception as exc:
            code = str(getattr(exc, "status_code", None) or getattr(exc, "code", None) or type(exc).__name__)
            # After a lost answer the claim runs out first. Then the entry is looked for before another is made.
            wait = {} if getattr(exc, "uncertain", False) else again
            self.store.update_failed_fee(
                tx_hash,
                {"status": "FAILED", "error_code": code, **wait},
                "FAILED_PAYMENT_FEE_NOT_BOOKED",
            )
            return "FAILED"
        self.store.update_failed_fee(
            tx_hash,
            {
                "status": "RECORDED",
                "error_code": None,
                "entry_id": entry.payment_entry_id if entry else None,
            },
            "FAILED_PAYMENT_FEE_BOOKED" if entry else None,
        )
        return "RECORDED"

    def _failed_fee(self, payment: dict) -> int | None:
        """Ask the provider again for a fee it could not name when the payment failed."""
        # The local-key path keeps only the hash of a failed transaction, and looks payments up by this field.
        known = {
            **payment,
            "provider_transaction_id": payment.get("provider_transaction_id") or payment["transaction_hash"],
        }
        try:
            found = self.payment_provider.inspect_payment(known)
        except Exception:
            return None
        return found.fee_units if found.transaction_hash == payment["transaction_hash"] else None

    def _payment_failed(self, invoice: InvoiceRecord) -> None:
        for failed in self.store.due_failed_fees(invoice.id):
            self.book_failed_fee(failed)

    def _corrects(self, invoice: InvoiceRecord, bill: str) -> bool:
        """Whether the invoice's bill is a corrected copy of `bill`, as the accounting system said when it was linked."""
        return any(
            event["type"] == "ERP_PAYABLE_LINKED"
            and event["payload"].get("purchase_invoice_id") == invoice.purchase_invoice_id
            and bill in event["payload"].get("corrects", ())
            for event in self.store.events(invoice.id)
        )

    def _booking_mismatch(self, invoice: InvoiceRecord, payment: dict) -> tuple[str, str] | None:
        """Why this payment must not be booked on the invoice's bill, as a code and a sentence, or None.

        A failed payment can turn out to be paid after its invoice was linked to another bill. Payments from
        before the bill was stored with them can only be compared by amount. A corrected copy of the bill that was
        paid is the same debt, and the cancelled one takes no booking any more.
        """
        by_hand = " Nothing was booked. Book it by hand in the accounting system"
        then = ", then enter the number of that entry here."
        if payment.get("fee_units"):
            then += " The app books the network fee itself after that."
        paid = int(payment["permit"]["amount_units"])
        bill = payment.get("purchase_invoice_id")
        if bill and bill != invoice.purchase_invoice_id and not self._corrects(invoice, bill):
            return (
                PAID_FOR_ANOTHER_BILL,
                f"This payment of {units_to_usdc(paid)} USDC was made for bill {bill}, but the invoice is now linked "
                f"to {invoice.purchase_invoice_id}.{by_hand}, on bill {bill}{then} The app does not pay "
                f"{invoice.purchase_invoice_id} any more. If that bill is still open, pay it another way.",
            )
        owed = self.policy.converter.settlement_amount_usdc(invoice.amount_units, invoice.currency)
        if owed is not None and owed != paid:
            return (
                PAID_ANOTHER_AMOUNT,
                f"{units_to_usdc(paid)} USDC was paid, but the invoice says {units_to_usdc(owed)} USDC.{by_hand}, "
                f"with the amount that was paid{then}",
            )
        return None

    def _record_erp_failure(
        self, invoice: InvoiceRecord, payment: dict, exc: Exception, status_field: str, *, release_claim: bool = True
    ) -> str:
        """Record a failed writeback, and decide when it is worth trying again.

        An uncertain failure is not the same as a refusal. The write may have committed, so the retry
        must be soon and must reconcile rather than assume; that is why only a definite failure backs
        off, and why the lease is kept for an uncertain one.
        """
        error_code = getattr(exc, "status_code", None) or getattr(exc, "code", None) or type(exc).__name__
        uncertain = bool(getattr(exc, "uncertain", False))
        attempts = int(payment.get("erp_attempts") or 0)
        updates: dict[str, Any] = {
            status_field: "UNKNOWN" if uncertain else "PENDING",
            "erp_error_code": str(error_code),
        }
        if uncertain:
            # The write may have committed and the remote may still be working. Keep the claim, and
            # come back when it expires rather than racing the call whose outcome is unknown.
            updates["erp_attempts"] = attempts
            updates["erp_next_attempt_at"] = (
                utcnow() + timedelta(seconds=self.settings.writeback_lease_seconds)
            ).isoformat()
        else:
            updates["erp_attempts"] = attempts + 1
            updates["erp_next_attempt_at"] = self._next_writeback_attempt(attempts + 1)
            if release_claim:
                updates["erp_claimed_at"] = None
        self._update_payment(
            invoice.id,
            payment,
            updates,
            WorkflowState.ERP_PENDING.value,
            "ERP_WRITEBACK_UNCERTAIN" if uncertain else "ERP_WRITEBACK_FAILED",
            {
                "error_type": type(exc).__name__,
                "error_code": str(error_code),
                "uncertain": uncertain,
                "attempts": updates["erp_attempts"],
                "next_attempt_at": updates.get("erp_next_attempt_at"),
            },
        )
        return "UNCERTAIN" if uncertain else "FAILED"

    def _next_writeback_attempt(self, attempts: int) -> str:
        delay = retry_backoff_seconds(
            attempts,
            base=self.settings.writeback_backoff_seconds,
            cap=self.settings.writeback_backoff_max_seconds,
        )
        return (utcnow() + timedelta(seconds=delay)).isoformat()

    def _effective_decision(self, decision: dict | None, payment: dict | None) -> dict | None:
        """The stored decision as it counts now, for whoever shows it or acts on it.

        Once a payment exists the decision is history, and is returned as it was recorded.
        """
        if not decision or (payment is not None and payment.get("state") != WorkflowState.FAILED.value):
            return decision
        effective = {**decision, "policy_checks": _current_checks(decision, self.settings)}
        if _match_stands(effective["policy_checks"]) and not _match_stands(decision["policy_checks"]):
            # A match that was accepted, or offered for review, and no longer may be. The worker evaluates
            # the invoice again; until then nobody must read anything but "do not pay" next to that check.
            held = decision.get("action") == DecisionAction.HOLD.value
            action = DecisionAction.HOLD.value if held else DecisionAction.ESCALATE.value
            effective |= {"action": action, "reason": FLAGGED_REASON}
        return effective

    def get_invoice(self, invoice_id: str) -> dict[str, Any]:
        invoice = self._invoice_or_404(invoice_id)
        state = self.store.get_state(invoice_id) or WorkflowState.RECEIVED.value
        decision = self.store.get_decision(invoice_id)
        payment = self.store.get_payment(invoice_id)
        effective = self._effective_decision(decision, payment)
        if effective is not None and decision is not None and effective["action"] != decision["action"]:
            state = WorkflowState.ESCALATED.value if state in UNDECIDED_BY_A_PERSON else state
        decision = effective
        return {
            "invoice": {
                "id": invoice.id,
                "supplier_id": invoice.supplier_id,
                "invoice_number": invoice.invoice_number,
                "invoice_date": invoice.invoice_date.isoformat(),
                "due_date": invoice.due_date.isoformat(),
                "amount": units_to_usdc(invoice.amount_units),
                "currency": invoice.currency,
                "invoice_payee_address": invoice.invoice_payee_address,
                "purchase_invoice_id": invoice.purchase_invoice_id,
                "purchase_order_ids": list(invoice.purchase_order_ids),
                "receipt_ids": list(invoice.receipt_ids),
                "source_document_hash": invoice.source_document_hash,
                "source_text_hash": invoice.source_text_hash,
            },
            "state": state,
            "decision": decision,
            "evidence": self.store.get_evidence_snapshot(invoice_id),
            "approvals": self.store.get_approval(invoice_id) or [],
            "payment": self._public_payment(payment, self.store.failed_fee(payment)),
            "next_actions": self._next_actions(invoice_id, state),
            "rejected": self.rejected(invoice_id),
        }

    def _next_actions(self, invoice_id: str, state: str) -> list[dict[str, Any]]:
        """Machine-readable guidance for the operator or UI. Advisory only."""
        actions = self._open_next_actions(invoice_id, state)
        payment = self.store.get_payment(invoice_id)
        if not self.rejected(invoice_id) or (payment and payment.get("state") != WorkflowState.FAILED.value):
            return actions
        # Evaluating and linking are refused until it is reopened. A review can still be recorded directly.
        kept = [action for action in actions if action["action"] in {"review", "resolve_blocking_evidence"}]
        return [
            *kept,
            {
                "action": "reopen",
                "method": "POST",
                "path": f"/invoices/{invoice_id}/reopen",
                "reason": "A reviewer rejected this invoice. Nothing evaluates or pays it until a reviewer reopens it.",
                "requires_human_token": True,
                "body": {"reviewer": "<name>", "note": "<why>"},
            },
        ]

    def _open_next_actions(self, invoice_id: str, state: str) -> list[dict[str, Any]]:
        """What comes next for an invoice, leaving a rejection aside."""
        decision = self.store.get_decision(invoice_id)
        payment = self.store.get_payment(invoice_id)
        current = _current_checks(decision, self.settings)
        checks = {check["code"]: check for check in current}
        base = f"/invoices/{invoice_id}"

        if not decision:
            return [
                {
                    "action": "evaluate",
                    "method": "POST",
                    "path": f"{base}/evaluate",
                    "reason": "No decision has been recorded yet.",
                }
            ]
        if state in {WorkflowState.ERP_RECORDED.value}:
            return []
        if payment and payment.get("confirmation_status") == "CONFIRMED" and payment.get("erp_status") != "RECORDED":
            mismatch = self._booking_mismatch(self._invoice_or_404(invoice_id), payment)
            if mismatch and payment.get("erp_error_code") in BOOKING_MISMATCHES:
                return [
                    {
                        "action": "book_by_hand",
                        "method": "POST",
                        "path": f"{base}/payment/booked-by-hand",
                        "reason": mismatch[1],
                        "body": {"entry_id": "<number of the entry>"},
                    }
                ]
            return [
                {
                    "action": "retry_erp_writeback",
                    "method": "POST",
                    "path": f"{base}/payment/erp-writeback",
                    "reason": "Settlement is confirmed but the ERPNext writeback has not completed. This cannot resubmit funds.",
                }
            ]
        if payment and payment.get("state") == WorkflowState.FAILED.value:
            if state == WorkflowState.FAILED.value:
                return [
                    {
                        "action": "evaluate",
                        "method": "POST",
                        "path": f"{base}/evaluate",
                        "reason": "The last attempt failed. Evaluate again before a new attempt.",
                    }
                ]
            # Re-evaluated since the failure: the new decision says what comes next, exactly as for an
            # invoice that was never paid. A new authorization still waits for the old permit's expiry.
            payment = None
        if payment and state == WorkflowState.NEEDS_RECONCILIATION.value:
            return [
                {
                    "action": "reconcile_payment",
                    "method": "POST",
                    "path": f"{base}/payment/reconcile",
                    "reason": WITHHELD_REASONS.get(
                        payment.get("withheld_reason") or "",
                        "Payment outcome is uncertain; reconcile against the provider and on-chain state.",
                    ),
                }
            ]
        if payment:
            return [
                {
                    "action": "inspect_payment",
                    "method": "GET",
                    "path": base,
                    "reason": f"A payment is already {payment.get('state')}.",
                }
            ]

        failed = [code for code, check in checks.items() if not check.get("passed")]
        if "screening_flagged" in failed and not checks["screening_flagged"].get("overridable"):
            return [
                {
                    "action": "resolve_blocking_evidence",
                    "method": None,
                    "path": None,
                    "reason": FLAGGED_REASON,
                }
            ]
        if "erp_link_required" in failed:
            return [
                {
                    "action": "link_erp_invoice",
                    "method": "POST",
                    "path": f"{base}/link",
                    "reason": "Link this captured invoice to an ERPNext payable before it can be paid.",
                    "requires_human_token": True,
                    "body": {"purchase_invoice_id": "<ERPNext Purchase Invoice name>", "reviewer": "<name>"},
                }
            ]
        if decision["action"] == DecisionAction.PAY_NOW.value and not self._may_send():
            return [
                {
                    "action": "allow_payments",
                    "method": "POST",
                    "path": "/guard/unpause",
                    "reason": str(self._stopped_error()),
                }
            ]
        if decision["action"] == DecisionAction.PAY_NOW.value:
            return [
                {
                    "action": "authorize_payment",
                    "method": "POST",
                    "path": f"{base}/payment",
                    "reason": "Deterministic checks passed; a one-time exact authorization can be issued.",
                }
            ]
        if decision["action"] == DecisionAction.ESCALATE.value:
            to_review = sorted(
                check["code"]
                for check in current
                if check.get("requires_human") and check.get("overridable") and not check.get("passed")
            )
            # An approval cannot release the invoice while one of these fails, so correcting it comes
            # first. An invoice that is not due yet only waits, exactly as the policy treats it.
            blocking = _beyond_approval(current)
            if to_review and not blocking:
                reviews = self._reviews(self._invoice_or_404(invoice_id), decision)
                return [
                    {
                        "action": "review",
                        "method": "POST",
                        "path": f"{base}/approval",
                        "reason": "A human must acknowledge each listed exception.",
                        "requires_human_token": True,
                        "acknowledged_checks": to_review,
                        "approvals_needed": reviews.needed,
                        "approved_by": [
                            (given.get("reviewer_identity") or {}).get("subject") or given["reviewer"]
                            for given in reviews.accepted_by(set(to_review))
                        ],
                        "note": "A reviewer cannot change the payment destination.",
                    }
                ]
            return [
                {
                    "action": "resolve_blocking_evidence",
                    "method": None,
                    "path": None,
                    "reason": "Blocked by evidence that human approval cannot override: "
                    + ", ".join(sorted(blocking or failed)),
                }
            ]
        if decision["action"] == DecisionAction.WAIT.value:
            return [
                {
                    "action": "wait",
                    "method": None,
                    "path": None,
                    "reason": decision.get("reason", "Invoice is not due yet."),
                }
            ]
        return [
            {
                "action": "resolve_blocking_evidence",
                "method": None,
                "path": None,
                "reason": decision.get("reason", "Payment is held."),
            }
        ]

    def list_invoices(self) -> list[dict[str, Any]]:
        return [self.get_invoice(invoice.id) for invoice, _ in self.store.list_invoices()]

    def invoice_page(self, limit: int, after: int | None = None) -> tuple[list[dict[str, Any]], int | None, int]:
        """One page of the invoice list, as list_invoices shapes each row."""
        ids, next_key, total = self.store.invoice_page(limit, after)
        return [self.get_invoice(invoice_id) for invoice_id in ids], next_key, total

    def events(self, invoice_id: str) -> list[dict[str, Any]]:
        self._invoice_or_404(invoice_id)
        return self.store.events(invoice_id)

    def _load_context(self, invoice: InvoiceRecord) -> dict[str, Any]:
        accounting = self.accounting.get_invoice_evidence(invoice)
        recipient = accounting.supplier.approved_wallet if accounting.supplier else None
        try:
            screening = self.screener.screen(accounting.supplier, recipient)
        except Exception:
            screening = ScreeningResult(
                status=ScreeningStatus.UNAVAILABLE,
                provider=getattr(self.screener, "name", "unknown"),
                subject=accounting.supplier.name if accounting.supplier else "unknown",
                wallet=recipient,
                reason="The screening provider raised an error; payment remains blocked.",
            )
        treasury = self.payment_provider.get_balance()
        amount = self.policy.converter.settlement_amount_usdc(invoice.amount_units, invoice.currency) or 0
        today = date.today()
        discount_due = bool(
            invoice.discount_deadline
            and today <= invoice.discount_deadline <= today + timedelta(days=self.settings.payment_due_window_days)
            and invoice.discount_percent
            and Decimal(invoice.discount_percent) > self.settings.discount_min_percent
        )
        return {
            "accounting": accounting,
            "screening": screening,
            "treasury": treasury,
            # Derived once, from the same tier-aware limit the policy applies, so the advisory
            # layer and the authoritative gate can never disagree about the amount.
            "over_limit": amount > self._automatic_limit_units(screening),
            "screening_handled_by_limit": self._screening_handled_by_limit(screening),
            "reserve_breach": amount <= 0 or treasury.balance_units - amount < self.settings.min_reserve_units,
            "discount_due": discount_due,
            "settlement_supported": self.policy.converter.settlement_amount_usdc(invoice.amount_units, invoice.currency)
            is not None,
            "accounting_source_consistent": accounting_source_consistency(invoice, accounting, self.policy.converter)[
                0
            ],
        }

    def _automatic_limit_units(self, screening) -> int:
        """The automatic limit for this counterparty's risk tier, shared with the policy."""
        from .risk import effective_limit_units, limit_replaces_review

        if limit_replaces_review(self.settings, screening.status):
            return effective_limit_units(self.settings, screening.status)
        return self.settings.max_invoice_units

    def _screening_handled_by_limit(self, screening) -> bool:
        """True when an unclear screening result is handled by a reduced limit, not a reviewer."""
        from .risk import limit_replaces_review

        return limit_replaces_review(self.settings, screening.status)

    def _agent_context(self, invoice: InvoiceRecord, context: dict[str, Any]) -> dict[str, Any]:
        return {
            "invoice": invoice,
            "accounting": context["accounting"],
            "screening": context["screening"],
            "treasury": context["treasury"],
            "over_limit": context["over_limit"],
            "reserve_breach": context["reserve_breach"],
            "discount_due": context["discount_due"],
            "settlement_supported": context["settlement_supported"],
            "accounting_source_consistent": context["accounting_source_consistent"],
            "screening_handled_by_limit": context.get("screening_handled_by_limit", False),
            "today": date.today(),
            "due_window": timedelta(days=self.settings.payment_due_window_days),
            "automatic_limit_usdc": self.settings.max_invoice_usdc,
            "reserve_floor_usdc": self.settings.min_reserve_usdc,
        }

    def _decide(
        self,
        invoice: InvoiceRecord,
        context: dict[str, Any],
        recommendation: AgentRecommendation,
        approval: list | None,
        recorded: tuple[RecordedInvoice, ...] | None = None,
    ) -> Decision:
        """Evaluate one invoice. `recorded` lets a plan share one read of the history between invoices;
        without it the history is read now, which is what every recorded decision and payment does."""
        if recorded is None:
            history = load_invoice_history(self.store, invoice, self.policy.converter)
        else:
            history = invoice_history(recorded, invoice.id)
        return self.policy.evaluate(
            invoice,
            context["accounting"],
            context["treasury"],
            context["screening"],
            recommendation,
            approval,
            history=history,
        )

    @staticmethod
    def _snapshot(invoice: InvoiceRecord, context: dict[str, Any]) -> dict[str, Any]:
        evidence: AccountingEvidence = context["accounting"]
        supplier = evidence.supplier
        treasury: TreasurySnapshot = context["treasury"]
        return {
            "source_invoice_hash": invoice_fingerprint(invoice),
            "supplier": {
                "id": supplier.id,
                "name": supplier.name,
                "approved_wallet": supplier.approved_wallet,
                "wallet_verified": supplier.wallet_verified,
                "wallet_version": supplier.wallet_version,
            }
            if supplier
            else None,
            "purchase_orders": [
                {
                    "id": po.id,
                    "supplier_id": po.supplier_id,
                    "status": po.status,
                    "lines": [line.__dict__ for line in po.lines],
                }
                for po in evidence.purchase_orders
            ],
            "receipts": [
                {
                    "id": receipt.id,
                    "supplier_id": receipt.supplier_id,
                    "status": receipt.status,
                    "lines": [line.__dict__ for line in receipt.lines],
                }
                for receipt in evidence.receipts
            ],
            "duplicate_invoice_id": evidence.duplicate_invoice_id,
            "invoice_status": evidence.invoice_status,
            "accounting_source_invoice": {
                "id": evidence.source_invoice_id,
                "number": evidence.source_invoice_number,
                "supplier_id": evidence.source_supplier_id,
                "amount_units": evidence.source_invoice_amount_units,
                "currency": evidence.source_invoice_currency,
                "lines": [asdict(line) for line in evidence.source_invoice_lines],
            },
            "screening": context["screening"].to_dict(),
            "treasury": {
                "balance_units": treasury.balance_units,
                "balance_usdc": units_to_usdc(treasury.balance_units),
                "captured_at": treasury.captured_at.isoformat(),
                "evidence_id": treasury.evidence_id,
                "source": treasury.source,
            },
        }

    def _invoice_or_404(self, invoice_id: str) -> InvoiceRecord:
        invoice = self.store.get_invoice(invoice_id)
        if not invoice:
            raise WorkflowError(404, "invoice_not_found", "Invoice was not found.")
        return invoice

    @staticmethod
    def _state_for_decision(action: DecisionAction) -> WorkflowState:
        return {
            DecisionAction.PAY_NOW: WorkflowState.ELIGIBLE,
            DecisionAction.WAIT: WorkflowState.WAITING,
            DecisionAction.HOLD: WorkflowState.HELD,
            DecisionAction.ESCALATE: WorkflowState.ESCALATED,
        }[action]

    @staticmethod
    def _submission_updates(result: PaymentSubmission, payment: dict) -> dict[str, Any]:
        return {
            "provider_transaction_id": result.provider_transaction_id,
            "transaction_hash": result.transaction_hash,
            **_merged_fee(payment, result),
            "failure_code": result.failure_code,
        }

    @staticmethod
    def _public_payment(payment: dict | None, failed_fee: dict | None = None) -> dict | None:
        if not payment:
            return None
        # Signatures are not secrets, but they are not needed by invoice readers. Do not
        # return reusable authorization material from the public status endpoint.
        public = {
            key: payment.get(key)
            for key in (
                "payment_id",
                "state",
                "transaction_hash",
                "provider_transaction_id",
                "provider_stage",
                "confirmation_status",
                "fee_units",
                "fee_breakdown",
                "erp_status",
                "erp_entry_id",
                "erp_fee_status",
                "erp_fee_entry_id",
                "failure_code",
                "withheld_reason",
            )
            if key in payment
        }
        public["simulated"] = is_simulated(payment)
        if failed_fee and payment.get("state") == WorkflowState.FAILED.value:
            public["erp_fee_entry_id"] = failed_fee["entry_id"]
            public["erp_fee_status"] = failed_fee["status"]
        permit = payment.get("permit") or {}
        if permit:
            public["permit_id"] = permit.get("payment_id")
            public["permit_expires_at"] = permit.get("expiry")
            public["permit_evidence_hash"] = permit.get("evidence_hash")
            # Where the money went, which the supplier record cannot answer once its wallet changes.
            public["recipient"] = permit.get("recipient")
        return public
