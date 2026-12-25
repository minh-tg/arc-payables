from __future__ import annotations

import hashlib
import statistics
import unicodedata
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Any

from .domain import (
    PAYABLE_INVOICE_STATUSES,
    USDC_SCALE,
    AccountingEvidence,
    ConfidenceAssessment,
    Decision,
    DecisionAction,
    EvidenceRef,
    InvoiceHistory,
    InvoiceRecord,
    PolicyCheck,
    RecentPayment,
    ScreeningStatus,
    SettledPayment,
    TreasurySnapshot,
    WorkflowState,
    is_evm_address,
    local_day,
    recorded_moment,
    units_to_usdc,
)
from .ports import AgentRecommendation, CurrencyConverter
from .risk import TIER_LIMIT_FACTORS, effective_limit_units, limit_replaces_review, risk_tier
from .screening import ScreeningResult
from .settings import Settings
from .store import canonical_json

#: Screening status to the policy check that reports it.
SCREENING_CHECK_CODES = {
    ScreeningStatus.FLAGGED: "screening_flagged",
    ScreeningStatus.INCONCLUSIVE: "screening_ambiguous",
    ScreeningStatus.UNAVAILABLE: "screening_unavailable",
}

OVERRIDABLE_CHECKS = {
    "payee_mismatch",
    "screening_unavailable",
    "screening_flagged",
    "screening_ambiguous",
    "amount_limit",
    "supplier_week_limit",
    "day_limit",
    "cash_reserve",
    "missing_purchase_order",
    "missing_receipt",
    "purchase_order_match",
    "receipt_match",
    "invoice_line_total",
    "supplier_record_changed",
    "supplier_wallet_changed",
    "amount_outlier",
}

#: What to say about an invoice whose supplier screening flagged, whatever else is wrong with it. Never
#: "correct it and try again": there is no record to fix, and the setting that would let it through is
#: the one that loosens screening.
FLAGGED_REASON = "Do not pay. This supplier matches a sanctions or risk list. Check the match first."


def reviewable_checks(settings: Settings) -> frozenset[str]:
    """The checks a reviewer may accept in this deployment, as it is configured now."""
    if settings.screening_positive_match_policy == "review":
        return frozenset(OVERRIDABLE_CHECKS)
    return frozenset(OVERRIDABLE_CHECKS - {"screening_flagged"})


def reviewer_may_clear(check: dict[str, Any], reviewable: frozenset[str]) -> bool:
    """Whether approve() accepts this recorded check, given reviewable_checks().

    A stored decision or case keeps the flag of the version and the settings that wrote it, so
    readers ask here instead of trusting it.
    """
    return bool(check.get("overridable")) and check.get("code") in reviewable


#: Risk signals that are notes only. A passed advisory check never opens a case, an alert or an
#: attention row; the console renders it with the neutral `Noted` badge. A test keeps this tuple
#: and the console's own ADVISORY_CHECKS set from drifting apart.
ADVISORY_CHECK_CODES = (
    "duplicate_number_other_supplier",
    "similar_amount_recent",
    "history_insufficient",
)

# ERPNext reports a *submitted* Purchase Order with a business status, never the literal
# "Submitted"; these values were observed on a live v15 sandbox (a fully billed/received order
# reports "Completed", and it reports "To Receive and Bill"/"To Bill" before that). A draft
# order reports "Draft" and a cancelled one "Cancelled", so a submitted state is still
# distinguishable from an unsubmitted one without trusting a docstatus flag alone.
PURCHASE_ORDER_STATUSES_PAYABLE = {
    "SUBMITTED",
    "TO RECEIVE AND BILL",
    "TO BILL",
    "TO RECEIVE",
    "COMPLETED",
    "CLOSED",
}
RECEIPT_STATUSES_PAYABLE = {
    "SUBMITTED",
    "TO BILL",
    "COMPLETED",
    "CLOSED",
}

DUPLICATE_LIVE_STATES = frozenset(
    {
        WorkflowState.RECEIVED.value,
        WorkflowState.EVIDENCE_CHECKING.value,
        WorkflowState.ELIGIBLE.value,
        WorkflowState.WAITING.value,
        WorkflowState.HELD.value,
        WorkflowState.ESCALATED.value,
        WorkflowState.AUTHORIZED.value,
        WorkflowState.SUBMITTED.value,
        WorkflowState.NEEDS_RECONCILIATION.value,
        WorkflowState.CONFIRMED.value,
        WorkflowState.ERP_PENDING.value,
        WorkflowState.ERP_RECORDED.value,
        # A failed payment leaves the bill owed and payable again, so it is still a live obligation.
        WorkflowState.FAILED.value,
        "OPEN",
        "PAID",
        *PAYABLE_INVOICE_STATUSES,
    }
)


def accounting_source_consistency(
    invoice: InvoiceRecord,
    accounting: AccountingEvidence,
    converter: CurrencyConverter,
) -> tuple[bool, str]:
    """Single source of truth for "does the accounting payable match this invoice?".

    Used by the deterministic policy (authoritative) and by the advisory agent (informational)
    so the two can never disagree about the conversion, currencies, or line items.
    """
    configured = (getattr(converter, "invoice_currency", "") or "").upper()
    target_currency = (accounting.source_invoice_currency or configured).upper()
    expected_erp_units: int | None
    if invoice.currency.upper() == target_currency:
        expected_erp_units = invoice.amount_units
    else:
        settlement_units = converter.settlement_amount_usdc(invoice.amount_units, invoice.currency)
        expected_erp_units = (
            converter.invoice_units_from_settlement(settlement_units, target_currency)
            if settlement_units is not None
            else None
        )
    present = all(
        (
            accounting.source_invoice_amount_units is not None,
            accounting.source_invoice_currency,
            accounting.source_invoice_number,
            accounting.source_supplier_id,
            accounting.source_invoice_id,
            accounting.source_invoice_lines,
        )
    )
    matches = bool(
        present
        and target_currency
        and expected_erp_units is not None
        and accounting.source_invoice_amount_units == expected_erp_units
        and str(accounting.source_invoice_currency).upper() == target_currency
        and accounting.source_invoice_number == invoice.invoice_number
        and accounting.source_supplier_id == invoice.supplier_id
        and accounting.source_invoice_id == (invoice.purchase_invoice_id or invoice.id)
        and _normalized_lines(accounting.source_invoice_lines) == _normalized_lines(invoice.lines)
    )
    if matches:
        detail = (
            "The amount, supplier and lines match the bill in the accounting system, "
            f"converted to {target_currency} at your exchange rate."
        )
    else:
        detail = "The invoice does not match a bill in the accounting system."
    return matches, detail


def _normalized_lines(lines) -> list:
    return sorted(
        (line.item_code, Decimal(line.quantity), line.amount_units, line.purchase_order_line_id or "") for line in lines
    )


def compute_evidence_hash(
    invoice: InvoiceRecord, accounting: AccountingEvidence, treasury: TreasurySnapshot, screening: ScreeningResult
) -> str:
    payload = _reviewed_evidence(invoice, accounting, screening)
    payload["treasury"] = {
        "balance_units": treasury.balance_units,
        "evidence_id": treasury.evidence_id,
        "source": treasury.source,
    }
    return "0x" + hashlib.sha256(canonical_json(payload).encode()).hexdigest()


def compute_review_hash(invoice: InvoiceRecord, accounting: AccountingEvidence, screening: ScreeningResult) -> str:
    """The evidence a reviewer judges: everything in the evidence hash except the treasury balance.

    An approval is bound to this, so paying another invoice does not void it. The balance is still
    checked at payment time by the reserve check, and an approval that waived the reserve is bound to
    the full evidence hash instead.
    """
    return (
        "0x" + hashlib.sha256(canonical_json(_reviewed_evidence(invoice, accounting, screening)).encode()).hexdigest()
    )


def _reviewed_evidence(
    invoice: InvoiceRecord, accounting: AccountingEvidence, screening: ScreeningResult
) -> dict[str, Any]:
    supplier = accounting.supplier
    payload = {
        "invoice_id": invoice.id,
        "supplier_id": invoice.supplier_id,
        "invoice_number": invoice.invoice_number,
        "invoice_date": invoice.invoice_date.isoformat(),
        "due_date": invoice.due_date.isoformat(),
        "amount_units": invoice.amount_units,
        "currency": invoice.currency.upper(),
        "candidate_payee": invoice.invoice_payee_address.lower() if invoice.invoice_payee_address else None,
        "source_text_hash": invoice.source_text_hash,
        "source_document_hash": invoice.source_document_hash,
        "lines": [asdict(line) for line in invoice.lines],
        "purchase_order_ids": invoice.purchase_order_ids,
        "receipt_ids": invoice.receipt_ids,
        "discount_percent": invoice.discount_percent,
        "discount_deadline": invoice.discount_deadline.isoformat() if invoice.discount_deadline else None,
        "supplier": asdict(supplier) if supplier else None,
        "purchase_orders": [asdict(po) for po in accounting.purchase_orders],
        "receipts": [asdict(receipt) for receipt in accounting.receipts],
        "duplicate_invoice_id": accounting.duplicate_invoice_id,
        "invoice_status": accounting.invoice_status,
        "source_invoice": {
            "amount_units": accounting.source_invoice_amount_units,
            "currency": accounting.source_invoice_currency,
            "invoice_number": accounting.source_invoice_number,
            "supplier_id": accounting.source_supplier_id,
            "invoice_id": accounting.source_invoice_id,
            "lines": [asdict(line) for line in accounting.source_invoice_lines],
        },
        "screening": {
            "status": screening.status.value,
            "provider": screening.provider,
            "dataset": screening.dataset,
            "wallet": screening.wallet,
            "response_hash": screening.response_hash,
            "matches": [match.to_dict() for match in screening.matches],
        },
    }
    return payload


def approval_is_current(approval: dict, evidence_hash: str, review_hash: str) -> bool:
    """Whether a recorded approval still applies to the evidence being evaluated now."""
    if "cash_reserve" in approval.get("acknowledged_checks", []) or not approval.get("review_hash"):
        # A reserve waiver was a judgement about the balance, and an approval recorded before
        # review hashes existed only knows the full hash.
        return approval.get("evidence_hash") == evidence_hash
    return approval.get("review_hash") == review_hash


def paid_recently(
    history: InvoiceHistory,
    now: datetime,
    window: timedelta,
    *,
    supplier_id: str | None = None,
    wallet: str | None = None,
) -> tuple[RecentPayment, ...]:
    """The payments of this window. A supplier is matched by its record or its wallet, so a second record
    for the same wallet does not start from zero."""
    return tuple(
        payment
        for payment in history.recent_payments
        if payment.at > now - window
        and (
            supplier_id is None
            or payment.supplier_id == supplier_id
            or (wallet is not None and (payment.recipient or "").lower() == wallet.lower())
        )
    )


def approvals_needed(settings: Settings, amount_units: int | None) -> int:
    """How many different reviewers have to accept an amount of this size, if it needs a reviewer at all.

    The policy passes the invoice plus what the supplier already got in 7 days. An amount that cannot be stated
    in USDC counts as large.
    """
    threshold = settings.second_approver_from_units
    if threshold is None:
        return 1
    return 2 if not amount_units or amount_units >= threshold else 1


def reviewer_key(approval: dict) -> tuple[str, ...]:
    """Who gave this approval. Without individual sign-in only the typed name is known, so its spelling is
    normalised, but nothing can prove that two names are two people."""
    identity = approval.get("reviewer_identity") or {}
    if identity.get("subject"):
        return ("identity", str(identity.get("issuer")), str(identity["subject"]))
    return ("name", " ".join(str(approval.get("reviewer") or "").split()).casefold())


@dataclass(frozen=True)
class Reviews:
    """The approvals that still apply to the evidence in front of the policy, one record per reviewer.

    A reviewer can accept only what fails at that moment, so a problem that appears later gets an approval of
    its own. That one adds to what the reviewer accepted before, as long as both still apply.
    """

    records: tuple[dict, ...] = ()
    needed: int = 1

    @classmethod
    def in_force(cls, approval: dict | list | None, evidence_hash: str, review_hash: str, needed: int) -> Reviews:
        given = approval if isinstance(approval, list) else [approval] if approval else []
        by_reviewer: dict[tuple[str, ...], dict] = {}
        for record in given:
            if not record.get("approved"):
                by_reviewer.clear()  # A rejection ends every approval before it.
            elif approval_is_current(record, evidence_hash, review_hash):
                key = reviewer_key(record)
                before = by_reviewer.get(key, {}).get("acknowledged_checks", [])
                accepted = sorted({*before, *record.get("acknowledged_checks", [])})
                by_reviewer[key] = {**record, "acknowledged_checks": accepted}
        return cls(tuple(by_reviewer.values()), needed)

    @property
    def complete(self) -> bool:
        return len(self.records) >= self.needed

    def accepted_by(self, codes: set[str]) -> list[dict]:
        """The approvals that accept every one of these checks."""
        return [record for record in self.records if codes <= set(record.get("acknowledged_checks", []))]

    def accept(self, code: str) -> bool:
        return len(self.accepted_by({code})) >= self.needed


def payment_window(settings: Settings, invoice: InvoiceRecord, today: date) -> tuple[bool, bool]:
    """Whether this invoice is inside the payment window, and whether a discount is expiring.

    Returns `(due_soon, discount_due)`. The policy waits exactly while both are false, and the worker
    re-evaluates a waiting invoice on exactly this condition, so both callers share one rule. A
    second copy in the worker could drift from the decision it exists to anticipate, and an invoice
    would then either wait for ever or be re-evaluated on every pass for ever.
    """
    horizon = today + timedelta(days=settings.payment_due_window_days)
    due_soon = invoice.due_date <= horizon
    discount_due = bool(
        invoice.discount_deadline
        and today <= invoice.discount_deadline <= horizon
        and invoice.discount_percent
        and Decimal(invoice.discount_percent) > settings.discount_min_percent
    )
    return due_soon, discount_due


# The duplicate check compares every invoice with every other, so a plan normalizes each stored number
# once per invoice it ranks. The result depends on the text alone, so it is safe to remember.
@lru_cache(maxsize=65536)
def normalize_invoice_number(value: str | None) -> str:
    """An invoice number compared without case, spacing, punctuation or leading zeros.

    NFKC folds lookalike characters, casefold removes case, everything outside ASCII letters and
    digits is dropped, and a run of digits keeps its trailing value ("0007" becomes "7", "000"
    becomes "0"). The result is used for comparison only; no stored number is rewritten.
    """
    folded = unicodedata.normalize("NFKC", str(value or "")).casefold()
    normalized: list[str] = []
    digits: list[str] = []
    for char in folded:
        if char.isascii() and char.isdigit():
            digits.append(char)
            continue
        if digits:
            normalized.append(_digits_without_leading_zeros(digits))
            digits = []
        if char.isascii() and char.isalpha():
            normalized.append(char)
    if digits:
        normalized.append(_digits_without_leading_zeros(digits))
    return "".join(normalized)


def _digits_without_leading_zeros(digits: list[str]) -> str:
    return "".join(digits).lstrip("0") or "0"


def _usdc_two(value_units: int | Decimal) -> str:
    return f"{Decimal(str(value_units)) / USDC_SCALE:.2f}"


def _supplier_record_changed_on(value: str | None) -> date | None:
    """The ERP `modified` timestamp, or None when only a version label is recorded.

    `wallet_version` carries the accounting record's `modified` time when a connector read a real
    record, and a plain label in fixtures. An unparseable label is not an age, so a version string
    can never produce a "changed recently" claim.
    """
    return local_day(value)


def _settled_amount_units(payment: dict) -> int | None:
    try:
        raw: Any = (payment.get("permit") or {}).get("amount_units")
        amount = int(raw)
    except (TypeError, ValueError):
        return None
    return amount if amount > 0 else None


@dataclass(frozen=True)
class RecordedInvoice:
    """One stored invoice as the history checks see it: its state, and its payment if it has one."""

    invoice: InvoiceRecord
    state: str
    settled: SettledPayment | None
    recent: RecentPayment | None = None


def read_recorded_invoices(store, converter: CurrencyConverter) -> tuple[RecordedInvoice, ...]:
    """Every recorded invoice and its settlement, from one read-only query.

    A payment without a settled date or a convertible positive amount is dropped rather than guessed
    at; the policy then reports insufficient history instead of a comparison it cannot support.
    """
    recorded: list[RecordedInvoice] = []
    for invoice, state, payment in store.invoices_with_payments():
        settled = _settled_payment(invoice, payment, converter) if payment else None
        recent = _recent_payment(invoice, payment, converter) if payment else None
        recorded.append(RecordedInvoice(invoice, state, settled, recent))
    return tuple(recorded)


def _recent_payment(invoice: InvoiceRecord, payment: dict, converter: CurrencyConverter) -> RecentPayment | None:
    """A payment that failed moved nothing. Every other one counts, also while its result is unclear."""
    at = recorded_moment(payment.get("authorized_at")) or recorded_moment(payment.get("settled_at"))
    amount = _settled_amount_units(payment) or converter.settlement_amount_usdc(invoice.amount_units, invoice.currency)
    if payment.get("state") == WorkflowState.FAILED.value or at is None or not amount:
        return None
    recipient = (payment.get("permit") or {}).get("recipient")
    return RecentPayment(invoice.supplier_id, recipient, amount, at, bool(payment.get("reviewed")))


def _settled_payment(invoice: InvoiceRecord, payment: dict, converter: CurrencyConverter) -> SettledPayment | None:
    settled_on = local_day(payment.get("settled_at"))
    amount_units = _settled_amount_units(payment)
    if amount_units is None:
        amount_units = converter.settlement_amount_usdc(invoice.amount_units, invoice.currency)
    if settled_on is None or amount_units is None or amount_units <= 0:
        return None
    recipient = (payment.get("permit") or {}).get("recipient")
    authorized_at = recorded_moment(payment.get("authorized_at"))
    return SettledPayment(invoice.id, invoice.supplier_id, amount_units, settled_on, recipient, authorized_at)


def invoice_history(recorded: Iterable[RecordedInvoice], invoice_id: str) -> InvoiceHistory:
    """The recorded invoices other than this one, as the history `evaluate` takes."""
    others = [item for item in recorded if item.invoice.id != invoice_id]
    return InvoiceHistory(
        tuple(item.invoice for item in others),
        tuple(item.settled for item in others if item.settled is not None),
        tuple((item.invoice.id, item.state) for item in others),
        tuple(item.recent for item in others if item.recent is not None),
    )


def load_invoice_history(store, invoice: InvoiceRecord, converter: CurrencyConverter) -> InvoiceHistory:
    """Read the other recorded invoices and their settlements now, before one evaluation.

    One read-only pass over the store, so `evaluate` stays a function of its inputs.
    """
    return invoice_history(read_recorded_invoices(store, converter), invoice.id)


def _duplicate_number_checks(
    invoice: InvoiceRecord,
    history: InvoiceHistory,
    settings: Settings,
    today: date,
    invoice_ref: str,
    ref,
) -> list[PolicyCheck]:
    """Invoice numbers that match this one after normalization, inside the look-back window.

    A live or paid record for the same supplier is a hard hold, and a reviewer cannot clear it.
    Cancelled and otherwise non-payable records are ignored. Another supplier is an advisory note;
    different suppliers may legitimately use the same number. Invoices dated more than `risk_duplicate_window_days`
    ago are not compared, so a legitimate annual number reused years later is not held. One dated in the future is.
    """
    target = normalize_invoice_number(invoice.invoice_number)
    if not target:
        return []
    window = settings.risk_duplicate_window_days
    same: list[InvoiceRecord] = []
    other: list[InvoiceRecord] = []
    states = dict(history.other_invoice_states)
    for candidate in history.other_invoices:
        if normalize_invoice_number(candidate.invoice_number) != target:
            continue
        if (today - candidate.invoice_date).days > window:
            continue
        if candidate.supplier_id == invoice.supplier_id:
            if states.get(candidate.id, "").upper() in DUPLICATE_LIVE_STATES:
                same.append(candidate)
        else:
            other.append(candidate)
    checks: list[PolicyCheck] = []
    ordered = sorted(same, key=lambda item: (item.invoice_number, item.id))
    if ordered:
        matched = ordered[0]
        matched_ref = ref(
            f"erp:purchase-invoice:{matched.purchase_invoice_id or matched.id}",
            "accounting_connector",
            "duplicate_invoice_number",
            matched.invoice_number,
        )
        checks.append(
            PolicyCheck(
                "duplicate_number_same_supplier",
                False,
                f"{matched.purchase_invoice_id or matched.invoice_number} from this supplier has the same number, "
                "apart from upper and lower case, spaces, punctuation or leading zeros.",
                (invoice_ref, matched_ref),
                False,
                False,
            )
        )
    ordered = sorted(other, key=lambda item: (item.invoice_number, item.id))
    if ordered:
        matched = ordered[0]
        other_ref = ref(
            f"invoice:{matched.id}:number",
            "invoice_record",
            "invoice_number",
            matched.invoice_number,
        )
        checks.append(
            PolicyCheck(
                "duplicate_number_other_supplier",
                True,
                f"Another supplier has an invoice with this number ({matched.purchase_invoice_id or matched.invoice_number}).",
                (invoice_ref, other_ref),
            )
        )
    return checks


def _similar_amount_check(
    invoice: InvoiceRecord,
    history: InvoiceHistory,
    converter: CurrencyConverter,
    settings: Settings,
    today: date,
    amount_ref: str,
    ref,
) -> PolicyCheck | None:
    """The nearest same-supplier invoice within the amount tolerance and date window, as a note."""
    target = converter.settlement_amount_usdc(invoice.amount_units, invoice.currency)
    if target is None or target <= 0:
        return None
    tolerance = settings.risk_near_amount_tolerance_percent / Decimal(100)
    candidates: list[tuple[InvoiceRecord, int]] = []
    for candidate in history.other_invoices:
        if candidate.supplier_id != invoice.supplier_id:
            continue
        age = (today - candidate.invoice_date).days
        if not 0 <= age <= settings.risk_near_amount_window_days:
            continue
        amount = converter.settlement_amount_usdc(candidate.amount_units, candidate.currency)
        if amount is None or amount <= 0:
            continue
        if Decimal(abs(amount - target)) / Decimal(max(amount, target)) > tolerance:
            continue
        candidates.append((candidate, amount))
    if not candidates:
        return None
    matched, amount = sorted(candidates, key=lambda item: (item[0].invoice_number, item[0].id))[0]
    matched_ref = ref(
        f"invoice:{matched.id}:amount",
        "invoice_record",
        "amount",
        f"{_usdc_two(amount)} USDC",
    )
    return PolicyCheck(
        "similar_amount_recent",
        True,
        f"The same supplier has a {_usdc_two(amount)} USDC invoice from {matched.invoice_date.isoformat()} "
        f"({matched.purchase_invoice_id or matched.invoice_number}), within "
        f"{settings.risk_near_amount_tolerance_percent.normalize()}% and {settings.risk_near_amount_window_days} days. "
        "This does not stop the payment.",
        (amount_ref, matched_ref),
    )


def _amount_history_checks(
    invoice: InvoiceRecord,
    history: InvoiceHistory,
    converter: CurrencyConverter,
    settings: Settings,
    reviews: Reviews,
    today: date,
    amount_ref: str,
) -> list[PolicyCheck]:
    """An amount far above this supplier's own settled history, or why it could not be compared.

    The comparison needs at least the configured number of settled amounts inside the window and a
    positive median. Anything less is an advisory note, never a block and never a guessed ratio.
    """
    window = settings.risk_history_window_days
    minimum = settings.risk_history_min_paid_count
    cutoff = today - timedelta(days=window)
    settled = [
        payment
        for payment in history.settled_payments
        if payment.supplier_id == invoice.supplier_id and cutoff <= payment.settled_on <= today
    ]
    if len(settled) < minimum:
        return [
            PolicyCheck(
                "history_insufficient",
                True,
                f"Only {len(settled)} payments in the last {window} days. {minimum} are needed to compare amounts.",
                (amount_ref,),
            )
        ]
    target = converter.settlement_amount_usdc(invoice.amount_units, invoice.currency)
    if target is None or target <= 0:
        return [
            PolicyCheck(
                "history_insufficient",
                True,
                "No exchange rate is set, so the amount was not compared.",
                (amount_ref,),
            )
        ]
    median = Decimal(str(statistics.median(payment.amount_units for payment in settled)))
    if median <= 0:
        return [
            PolicyCheck(
                "history_insufficient",
                True,
                "The past payments add up to zero, so the amount was not compared.",
                (amount_ref,),
            )
        ]
    multiple = Decimal(target) / median
    if multiple <= settings.risk_amount_outlier_multiple:
        return []
    acknowledged = reviews.accept("amount_outlier")
    return [
        PolicyCheck(
            "amount_outlier",
            acknowledged,
            f"{multiple:.1f} times the usual {_usdc_two(median)} USDC ({len(settled)} payments in {window} days). "
            f"A reviewer has to decide above {settings.risk_amount_outlier_multiple.normalize()} times.",
            (amount_ref,),
            True,
            True,
        )
    ]


def _supplier_record_changed_check(
    supplier,
    settings: Settings,
    reviews: Reviews,
    today: date,
    wallet_ref: str,
) -> PolicyCheck | None:
    """A recently edited supplier record, when an operator enables the review window."""
    window = settings.risk_supplier_record_review_days
    if window <= 0:
        return None
    changed_on = _supplier_record_changed_on(supplier.wallet_version)
    if changed_on is None:
        return None
    age = (today - changed_on).days
    # The accounting system states the time in its own zone, without naming it, so the date can be a day off
    # either way. An edit made just now must not look like tomorrow's, nor a recent one like an old one.
    if age < -1 or age > window + 1:
        return None
    when = "today" if age <= 0 else f"{age} day{'s' if age != 1 else ''} ago"
    acknowledged = reviews.accept("supplier_record_changed")
    return PolicyCheck(
        "supplier_record_changed",
        acknowledged,
        f"The supplier record was last edited {when} in the accounting system. "
        "It is not known which field was changed.",
        (wallet_ref,),
        True,
        True,
    )


def _last_paid_wallets(history: InvoiceHistory, supplier_id: str) -> set[str]:
    """The recipient of the settled payment to this supplier that was authorized last, lower-cased.

    Payments made before that time was stored are older than any that has it. Among those alone it is every
    recipient: a confirmation found late is recorded late, so their settlement days do not give the order.
    """
    paid = [payment for payment in history.settled_payments if payment.supplier_id == supplier_id and payment.recipient]
    if not paid:
        return set()
    authorized = [payment.authorized_at for payment in paid if payment.authorized_at is not None]
    last = [payment for payment in paid if payment.authorized_at == max(authorized)] if authorized else paid
    return {(payment.recipient or "").lower() for payment in last}


def _supplier_wallet_changed_check(
    supplier, history: InvoiceHistory, reviews: Reviews, wallet_ref: str
) -> PolicyCheck | None:
    """The trusted wallet differs from where this supplier was last paid.

    The accounting system's verified flag survives an edit of the address beside it, so a changed
    payout address would otherwise be paid without anyone looking. A supplier never paid here has no
    previous wallet to compare with; the verified flag covers that first payment.
    """
    previous = _last_paid_wallets(history, supplier.id)
    if not previous:
        return None
    current = (supplier.approved_wallet or "").lower()
    if previous == {current}:
        return PolicyCheck(
            "supplier_wallet_changed",
            True,
            "Same wallet as at the last payment.",
            (wallet_ref,),
        )
    acknowledged = reviews.accept("supplier_wallet_changed")
    detail = (
        "A reviewer confirmed the supplier's new wallet."
        if acknowledged
        else "This supplier was paid at more than one wallet, and it is not known which came last."
        if current in previous
        else "The wallet is not the one used for the last payment."
    )
    return PolicyCheck("supplier_wallet_changed", acknowledged, detail, (wallet_ref,), True, True)


class DeterministicPolicy:
    def __init__(self, settings: Settings, converter: CurrencyConverter):
        self.settings = settings
        self.converter = converter

    def evaluate(
        self,
        invoice: InvoiceRecord,
        accounting: AccountingEvidence,
        treasury: TreasurySnapshot,
        screening: ScreeningResult,
        recommendation: AgentRecommendation,
        approval: dict | list | None = None,
        now: date | None = None,
        history: InvoiceHistory | None = None,
    ) -> Decision:
        today = now or date.today()
        evidence_hash = compute_evidence_hash(invoice, accounting, treasury, screening)
        review_hash = compute_review_hash(invoice, accounting, screening)
        moment = datetime.now(UTC) if now is None else datetime.combine(now, time.max).astimezone(UTC)
        wallet = accounting.supplier.approved_wallet if accounting.supplier else None
        supplier_week = paid_recently(
            history or InvoiceHistory(), moment, timedelta(days=7), supplier_id=invoice.supplier_id, wallet=wallet
        )
        usdc_amount = self.converter.settlement_amount_usdc(invoice.amount_units, invoice.currency)
        # Splitting a bill must not get around the second approver, so this counts the reviewed ones too.
        needed = approvals_needed(
            self.settings, usdc_amount and usdc_amount + sum(payment.amount_units for payment in supplier_week)
        )
        reviews = Reviews.in_force(approval, evidence_hash, review_hash, needed)
        refs: list[EvidenceRef] = []
        checks: list[PolicyCheck] = []
        missing: list[str] = []
        conflicts: list[str] = []

        def ref(ref_id: str, source: str, field: str, value: str | None = None) -> str:
            refs.append(EvidenceRef(ref_id, source, field, value))
            return ref_id

        inv = ref(f"invoice:{invoice.id}", "invoice_record", "invoice_id", invoice.id)
        amount_ref = ref(
            f"invoice:{invoice.id}:amount",
            "invoice_record",
            "amount",
            f"{units_to_usdc(invoice.amount_units)} {invoice.currency.upper()}",
        )
        due_ref = ref(f"invoice:{invoice.id}:due", "invoice_record", "due_date", invoice.due_date.isoformat())
        status_ok = accounting.invoice_status.upper() in PAYABLE_INVOICE_STATUSES
        checks.append(
            PolicyCheck(
                "invoice_payable", status_ok, f"Status in the accounting system: {accounting.invoice_status}.", (inv,)
            )
        )
        if not status_ok:
            missing.append("A submitted, outstanding Purchase Invoice is required.")

        duplicate_ok = accounting.duplicate_invoice_id is None
        duplicate_refs = (inv,)
        if accounting.duplicate_invoice_id:
            duplicate_refs = (
                ref(
                    f"erp:purchase-invoice:{accounting.duplicate_invoice_id}",
                    "accounting_connector",
                    "duplicate_invoice",
                    accounting.duplicate_invoice_id,
                ),
            )
            conflicts.append("An existing accounting invoice has the same supplier invoice reference.")
        checks.append(
            PolicyCheck(
                "duplicate_invoice",
                duplicate_ok,
                "No duplicate found." if duplicate_ok else "This bill is already in the accounting system.",
                duplicate_refs,
            )
        )
        if history is not None:
            duplicate_number_checks = _duplicate_number_checks(invoice, history, self.settings, today, inv, ref)
            checks.extend(duplicate_number_checks)
            if any(check.code == "duplicate_number_same_supplier" for check in duplicate_number_checks):
                conflicts.append("The same invoice number is already recorded for this supplier.")
                missing.append("Resolution of the duplicate invoice number in the source record.")

        supplier = accounting.supplier
        if supplier is None:
            # A reviewer cannot stand in for the record: the destination comes from it.
            checks.append(
                PolicyCheck(
                    "supplier_record", False, "The supplier was not found in the accounting system.", (), True, False
                )
            )
            missing.append("Trusted Supplier record.")
            recipient = None
        else:
            supplier_ref = ref(f"supplier:{supplier.id}", "trusted_supplier_record", "supplier_id", supplier.id)
            wallet_ref = ref(
                f"supplier:{supplier.id}:wallet", "trusted_supplier_record", "approved_wallet", supplier.approved_wallet
            )
            checks.append(PolicyCheck("supplier_record", True, "The supplier was found.", (supplier_ref,)))
            if supplier.payment_blocked:
                # Non-overridable on purpose. A supplier the accounting system has blocked is a
                # decision a finance team already took, and this system should not be able to
                # second-guess it, least of all through an approval form.
                checks.append(
                    PolicyCheck(
                        "supplier_blocked",
                        False,
                        f"Blocked in the accounting system: {supplier.blocked_reason or 'the supplier is on hold or disabled'}.",
                        (supplier_ref,),
                        False,
                        False,
                    )
                )
                missing.append("Clear the supplier's hold or disabled state in the accounting system.")
            recipient = supplier.approved_wallet
            wallet_address_valid = is_evm_address(supplier.approved_wallet)
            # Verification in the accounting system is the defence against a redirected payment, so
            # no reviewer can stand in for it: an unverified wallet holds the invoice until the
            # supplier record is verified, exactly as a supplier blocked in the books does.
            wallet_ok = wallet_address_valid and supplier.wallet_verified
            checks.append(
                PolicyCheck(
                    "wallet_unverified",
                    wallet_ok,
                    "The supplier wallet is verified."
                    if wallet_ok
                    else "The supplier wallet is missing, not valid or not verified.",
                    (wallet_ref,),
                    False,
                    False,
                )
            )
            if not supplier.approved_wallet:
                missing.append("Verified approved supplier wallet address.")
            elif not wallet_address_valid:
                missing.append(
                    "Correct the supplier wallet address in the accounting system; it is not a valid address."
                )
            elif not supplier.wallet_verified:
                missing.append("Verify the supplier wallet in the accounting system. A reviewer cannot accept it here.")
            if history is not None:
                wallet_changed = _supplier_wallet_changed_check(supplier, history, reviews, wallet_ref)
                if wallet_changed is not None:
                    checks.append(wallet_changed)
                    if not wallet_changed.passed:
                        conflicts.append("The trusted wallet differs from where this supplier was last paid.")
                        missing.append("Human confirmation of the supplier's changed wallet.")
            record_changed = _supplier_record_changed_check(supplier, self.settings, reviews, today, wallet_ref)
            if record_changed is not None:
                checks.append(record_changed)
                if not record_changed.passed:
                    missing.append("Human review of the recently changed supplier record.")

            candidate_ref: str | None = None
            if invoice.invoice_payee_address:
                candidate_ref = ref(
                    f"invoice:{invoice.id}:payee",
                    "untrusted_invoice_field",
                    "payee_address",
                    invoice.invoice_payee_address,
                )
            if not invoice.invoice_payee_address:
                # No redirect is being attempted, and the destination is taken only from the
                # trusted supplier record, so an absent payee field is not a payment risk.
                checks.append(
                    PolicyCheck(
                        "payee_mismatch",
                        True,
                        "The invoice does not show a wallet.",
                        (wallet_ref,),
                    )
                )
            else:
                matches = bool(recipient) and invoice.invoice_payee_address.lower() == (recipient or "").lower()
                acknowledged = reviews.accept("payee_mismatch")
                checks.append(
                    PolicyCheck(
                        "payee_mismatch",
                        matches or acknowledged,
                        "The invoice shows the same wallet as the supplier record."
                        if matches
                        else (
                            "A reviewer accepted the difference. The payment goes to the wallet in the supplier record."
                            if acknowledged
                            else "The invoice shows a different wallet than the supplier record."
                        ),
                        tuple([wallet_ref, candidate_ref] if candidate_ref else [wallet_ref]),
                        not matches,
                        not matches,
                    )
                )
                if not matches:
                    conflicts.append("Invoice payee differs from the approved supplier wallet.")
                    if not acknowledged:
                        missing.append("Human review of the invoice/supplier wallet mismatch.")

        if history is not None:
            history_checks = _amount_history_checks(
                invoice, history, self.converter, self.settings, reviews, today, amount_ref
            )
            checks.extend(history_checks)
            if any(not check.passed for check in history_checks):
                missing.append("Human review of the amount above this supplier's settled history.")
            similar = _similar_amount_check(invoice, history, self.converter, self.settings, today, amount_ref, ref)
            if similar is not None:
                checks.append(similar)

        invoice_lines_ref = ref(f"invoice:{invoice.id}:lines", "invoice_record", "line_items", str(len(invoice.lines)))
        lines_total = sum(line.amount_units for line in invoice.lines)
        line_total_match = bool(invoice.lines) and lines_total == invoice.amount_units
        line_total_waived = line_total_match or reviews.accept("invoice_line_total")
        checks.append(
            PolicyCheck(
                "invoice_line_total",
                line_total_waived,
                "The lines add up to the total."
                if line_total_match
                else (
                    "A reviewer accepted the difference."
                    if line_total_waived
                    else "The lines are missing or do not add up to the total."
                ),
                (invoice_lines_ref, amount_ref),
                not line_total_match,
                not line_total_match,
            )
        )
        if not line_total_match:
            conflicts.append("Invoice line total does not equal the billed amount.")
            missing.append("Reconciled invoice line amounts.")

        source_invoice_ref = ref(
            f"erp:purchase-invoice:{accounting.source_invoice_id or invoice.purchase_invoice_id or invoice.id}",
            "accounting_connector",
            "source_purchase_invoice",
            accounting.source_invoice_id,
        )
        if not accounting.invoice_linked:
            # A captured invoice is not payable until a human matches it to an ERPNext payable.
            # This is a business step, not an exception a reviewer can wave through, so it is
            # reported as its own non-overridable check instead of a data mismatch.
            checks.append(
                PolicyCheck(
                    "erp_link_required",
                    False,
                    "The invoice is not linked to a bill in the accounting system.",
                    (inv, source_invoice_ref),
                    False,
                    False,
                )
            )
            missing.append(
                "Link this captured invoice to an ERPNext payable record before it can be paid "
                "(POST /invoices/{invoice_id}/link)."
            )
        if accounting.invoice_linked:
            source_invoice_matches, source_invoice_detail = accounting_source_consistency(
                invoice, accounting, self.converter
            )
            checks.append(
                PolicyCheck(
                    "accounting_invoice_match",
                    source_invoice_matches,
                    source_invoice_detail,
                    (source_invoice_ref, amount_ref, invoice_lines_ref),
                    not source_invoice_matches,
                    False,
                )
            )
            if not source_invoice_matches:
                conflicts.append(
                    "The amount, currency, supplier or lines differ from the bill in the accounting system."
                )
                missing.append("Matching linked Purchase Invoice data from the accounting system.")

        po_refs: list[str] = []
        receipt_refs: list[str] = []
        order_items: dict[str, Any] = {}
        for order in accounting.purchase_orders:
            po_ref = ref(f"po:{order.id}", "purchase_order", "order_id", order.id)
            po_refs.append(po_ref)
            for line in order.lines:
                order_items[line.id] = line
        if accounting.purchase_orders:
            supplier_po_match = supplier is not None and all(
                po.supplier_id == supplier.id and po.status.upper() in PURCHASE_ORDER_STATUSES_PAYABLE
                for po in accounting.purchase_orders
            )
            po_lines_match = bool(invoice.lines) and all(
                line.purchase_order_line_id in order_items
                and order_items[line.purchase_order_line_id].item_code == line.item_code
                and Decimal(order_items[line.purchase_order_line_id].quantity) >= Decimal(line.quantity)
                and order_items[line.purchase_order_line_id].amount_units >= line.amount_units
                for line in invoice.lines
            )
            po_ok = supplier_po_match and po_lines_match
            if not po_lines_match:
                conflicts.append("Purchase Order line, item, or amount does not support the invoice.")
            po_waived = po_ok or reviews.accept("purchase_order_match")
            checks.append(
                PolicyCheck(
                    "purchase_order_match",
                    po_waived,
                    "The purchase order covers the invoice."
                    if po_ok
                    else (
                        "A reviewer accepted the difference."
                        if po_waived
                        else "The purchase order does not cover the invoice."
                    ),
                    tuple(po_refs),
                    not po_ok,
                    not po_ok,
                )
            )
        else:
            po_missing_waived = reviews.accept("missing_purchase_order")
            checks.append(
                PolicyCheck(
                    "missing_purchase_order",
                    po_missing_waived,
                    "No purchase order was found."
                    if not po_missing_waived
                    else "A reviewer accepted the invoice without a purchase order.",
                    (),
                    True,
                    True,
                )
            )
            missing.append("Purchase Order evidence.")

        for receipt in accounting.receipts:
            receipt_ref = ref(f"receipt:{receipt.id}", "purchase_receipt", "receipt_id", receipt.id)
            receipt_refs.append(receipt_ref)
        if accounting.receipts:
            received: dict[str, Decimal] = {}
            for receipt in accounting.receipts:
                if receipt.status.upper() not in RECEIPT_STATUSES_PAYABLE or (
                    supplier and receipt.supplier_id != supplier.id
                ):
                    conflicts.append(f"Receipt {receipt.id} is not submitted or is for a different supplier.")
                    continue
                for receipt_line in receipt.lines:
                    key = receipt_line.purchase_order_line_id or f"item:{receipt_line.item_code}"
                    received[key] = received.get(key, Decimal(0)) + Decimal(receipt_line.quantity)
            receipt_match = bool(invoice.lines) and all(
                received.get(line.purchase_order_line_id or f"item:{line.item_code}", Decimal(0))
                >= Decimal(line.quantity)
                for line in invoice.lines
            )
            receipt_waived = receipt_match or reviews.accept("receipt_match")
            checks.append(
                PolicyCheck(
                    "receipt_match",
                    receipt_waived,
                    "Everything billed was received."
                    if receipt_match
                    else (
                        "A reviewer accepted the difference."
                        if receipt_waived
                        else "The receipts do not cover the billed quantities."
                    ),
                    tuple(receipt_refs),
                    not receipt_match,
                    not receipt_match,
                )
            )
            if not receipt_match:
                conflicts.append("Receipt quantities do not cover all invoiced quantities.")
        else:
            receipt_missing_waived = reviews.accept("missing_receipt")
            checks.append(
                PolicyCheck(
                    "missing_receipt",
                    receipt_missing_waived,
                    "No goods receipt was found."
                    if not receipt_missing_waived
                    else "A reviewer accepted the invoice without a goods receipt.",
                    (),
                    True,
                    True,
                )
            )
            missing.append("Purchase Receipt evidence.")

        currency_ok = self.converter.settlement_amount_usdc(invoice.amount_units, invoice.currency) is not None
        if invoice.currency.upper() == "USDC":
            currency_detail = "The invoice is in USDC."
        elif currency_ok:
            converted_usdc = self.converter.settlement_amount_usdc(invoice.amount_units, invoice.currency) or 0
            currency_detail = (
                f"The {invoice.currency.upper()} amount is {units_to_usdc(converted_usdc)} USDC at your exchange rate."
            )
        else:
            currency_detail = f"No exchange rate is set for {invoice.currency.upper()}."
        checks.append(
            PolicyCheck("settlement_currency", currency_ok, currency_detail, (amount_ref,), not currency_ok, False)
        )
        if not currency_ok:
            missing.append("Explicit currency conversion configuration; MVP accepts USDC-denominated invoices only.")

        balance_ref = ref(
            treasury.evidence_id,
            treasury.source,
            "usdc_balance",
            f"{units_to_usdc(treasury.balance_units)} USDC at {treasury.captured_at.isoformat()}",
        )
        amount_units = self.converter.settlement_amount_usdc(invoice.amount_units, invoice.currency) or 0
        # The automatic limit is scaled by the counterparty's risk tier, so an unclear
        # screening result buys a smaller unattended payment rather than a refusal. Tiering
        # never grants authority: flagged or unavailable screening keeps its own review check.
        tier = risk_tier(screening.status)
        # Risk-tiered limits are opt-in. The default posture requires a human when screening is
        # unclear, and scaling the amount on top would ask for the same risk decision twice.
        # When the operator opts into reduced-limit handling, the screening check below stops
        # requiring a human for the unclear tiers and this check carries the consequence.
        tier_limited = limit_replaces_review(self.settings, screening.status)
        limit_units = (
            effective_limit_units(self.settings, screening.status) if tier_limited else self.settings.max_invoice_units
        )
        over_limit = amount_units > limit_units
        if limit_units == self.settings.max_invoice_units:
            limit_detail = (
                f"Within the automatic limit of {self.settings.max_invoice_usdc} USDC."
                if not over_limit
                else f"Above the automatic limit of {self.settings.max_invoice_usdc} USDC."
            )
        else:
            limit_detail = (
                f"Within the lower automatic limit of {units_to_usdc(limit_units)} USDC for screening result "
                f"{tier} (full limit {self.settings.max_invoice_usdc} USDC)."
                if not over_limit
                else f"Above the lower automatic limit of {units_to_usdc(limit_units)} USDC for screening result "
                f"{tier} (full limit {self.settings.max_invoice_usdc} USDC)."
            )
        checks.append(
            PolicyCheck(
                "amount_limit",
                not over_limit or reviews.accept("amount_limit"),
                limit_detail,
                (amount_ref,),
                over_limit,
                over_limit,
            )
        )
        if over_limit and not reviews.accept("amount_limit"):
            missing.append("Human approval for amount above configured automatic limit.")

        # The limit above is per invoice. What went out without a reviewer also adds up, per supplier and in total.
        week_limit = self.settings.max_supplier_week_units
        if tier_limited:
            week_limit = int(week_limit * TIER_LIMIT_FACTORS[tier])
        day = paid_recently(history or InvoiceHistory(), moment, timedelta(hours=24))
        # An invoice that is due in a month is not part of this week. It is counted when it can be paid.
        payable_now = any(payment_window(self.settings, invoice, today))
        for limit_code, payments, limit, whom, window in (
            ("supplier_week_limit", supplier_week, week_limit, "to this supplier", "7 days"),
            ("day_limit", day, self.settings.max_day_units, "in total", "24 hours"),
        ):
            total = amount_units + sum(payment.amount_units for payment in payments if not payment.reviewed)
            too_much = payable_now and not over_limit and total > limit
            checks.append(
                PolicyCheck(
                    limit_code,
                    not too_much or reviews.accept(limit_code),
                    "Not counted, because an amount this high needs a reviewer anyway."
                    if over_limit
                    else "Counted once the invoice is due."
                    if not payable_now
                    else f"{units_to_usdc(total)} USDC {whom} within {window} without a reviewer, with this invoice. "
                    f"The limit is {units_to_usdc(limit)} USDC.",
                    (amount_ref,),
                    too_much,
                    too_much,
                )
            )
            if too_much and not reviews.accept(limit_code):
                missing.append(f"Human approval, because too much would go out {whom} within {window}.")

        reserve_breach = amount_units <= 0 or treasury.balance_units - amount_units < self.settings.min_reserve_units
        checks.append(
            PolicyCheck(
                "cash_reserve",
                not reserve_breach or reviews.accept("cash_reserve"),
                f"The reserve of {self.settings.min_reserve_usdc} USDC stays intact."
                if not reserve_breach
                else f"The payment would use part of the {self.settings.min_reserve_usdc} USDC reserve.",
                (balance_ref, amount_ref),
                reserve_breach,
                reserve_breach,
            )
        )
        if reserve_breach and not reviews.accept("cash_reserve"):
            missing.append("Human review of the configured cash-reserve breach.")

        age_seconds = (datetime.now(UTC) - treasury.captured_at).total_seconds()
        fresh = 0 <= age_seconds <= self.settings.max_treasury_snapshot_age_seconds
        checks.append(
            PolicyCheck(
                "treasury_fresh",
                fresh,
                "The balance is up to date." if fresh else "The balance is out of date.",
                (balance_ref,),
                not fresh,
                False,
            )
        )
        if not fresh:
            missing.append("Current treasury balance snapshot.")

        screen_ref = ref(
            f"screening:{supplier.id if supplier else invoice.supplier_id}",
            f"screening_provider:{screening.provider}",
            "address_screening",
            screening.status.value,
        )

        code = SCREENING_CHECK_CODES.get(screening.status)
        if code is None:
            checks.append(
                PolicyCheck(
                    "address_screening",
                    True,
                    screening.reason or "No match on a sanctions or risk list.",
                    (screen_ref,),
                )
            )
        else:
            # A confirmed risk-topic hit is not something a reviewer clears on the invoice by
            # default: SCREENING_POSITIVE_MATCH_POLICY=review makes it acknowledgeable for
            # operators who verify positives out of band.
            overridable = (
                screening.status != ScreeningStatus.FLAGGED or self.settings.screening_positive_match_policy == "review"
            )
            acknowledged = overridable and reviews.accept(code)
            detail = screening.reason or "The screening result needs a review."
            if acknowledged:
                detail += " A reviewer accepted this result."
            if tier_limited:
                checks.append(
                    PolicyCheck(
                        code,
                        True,
                        (screening.reason or "The screening result is unclear.")
                        + " Your settings allow a lower automatic limit instead of a review.",
                        (screen_ref,),
                        False,
                        overridable,
                    )
                )
            else:
                checks.append(PolicyCheck(code, acknowledged, detail, (screen_ref,), True, overridable))
                if not acknowledged:
                    missing.append(f"Human review for screening result: {screening.status.value.lower()}.")

        duplicate_ok = duplicate_ok
        if accounting.duplicate_invoice_id:
            missing.append("Resolution of duplicate accounting invoice.")
        if accounting.invoice_status.upper() not in PAYABLE_INVOICE_STATUSES:
            missing.append("A payable, submitted invoice in ERPNext.")

        today_ref = ref(
            f"treasury:policy:{self.settings.policy_version}",
            "policy_configuration",
            "payment_due_window_days",
            str(self.settings.payment_due_window_days),
        )
        due_soon, discount_due = payment_window(self.settings, invoice, today)
        terms_ref = ref(
            f"invoice:{invoice.id}:terms", "invoice_record", "payment_terms", invoice.payment_terms or "not supplied"
        )
        discount_ref = ref(
            f"invoice:{invoice.id}:discount",
            "invoice_record",
            "discount_deadline",
            invoice.discount_deadline.isoformat() if invoice.discount_deadline else None,
        )
        if invoice.discount_percent and invoice.discount_deadline and discount_due:
            discount_check = PolicyCheck(
                "early_discount",
                True,
                f"{invoice.discount_percent}% discount if paid by {invoice.discount_deadline.isoformat()}.",
                (terms_ref, discount_ref),
            )
            checks.append(discount_check)
        else:
            checks.append(
                PolicyCheck("early_discount", True, "No discount for paying early.", (terms_ref, discount_ref))
            )
        checks.append(
            PolicyCheck(
                "payment_timing",
                due_soon or discount_due,
                "Due soon, or cheaper if paid now." if due_soon or discount_due else "Not due yet.",
                (due_ref, terms_ref, discount_ref, today_ref),
            )
        )

        non_overridable_blockers = []
        for check in checks:
            if check.passed or check.code == "payment_timing":
                continue
            if check.overridable and check.code in OVERRIDABLE_CHECKS:
                continue
            non_overridable_blockers.append(check)
        all_passed = all(check.passed for check in checks)
        manual_checks = [check for check in checks if check.requires_human and not check.passed]
        human_exception_approved = reviews.complete and not manual_checks

        if not accounting.invoice_linked:
            action = DecisionAction.HOLD
            reason = "The invoice is not linked to a bill in the accounting system. Link it, then run the checks again."
        elif accounting.duplicate_invoice_id or not status_ok:
            action = DecisionAction.HOLD
            reason = "The bill in the accounting system is a duplicate or is not open."
        elif non_overridable_blockers and any(check.requires_human for check in non_overridable_blockers):
            action = DecisionAction.ESCALATE
            reason = "A check failed that a reviewer cannot accept. Fix the problem, then run the checks again."
        elif non_overridable_blockers:
            action = DecisionAction.HOLD
            reason = "A check failed that a reviewer cannot accept."
        elif manual_checks:
            action = DecisionAction.ESCALATE
            if needed == 1:
                reason = "A reviewer has to decide."
            elif reviews.accepted_by({check.code for check in manual_checks}):
                reason = "One reviewer accepted the problems. A second person has to accept them too."
            else:
                reason = "Two reviewers have to decide."
        elif not due_soon and not discount_due:
            action = DecisionAction.WAIT
            reason = "Not due yet, and paying early saves nothing."
        elif all_passed and (recommendation.action == DecisionAction.PAY_NOW.value or human_exception_approved):
            action = DecisionAction.PAY_NOW
            reason = (
                recommendation.reason
                if recommendation.action == DecisionAction.PAY_NOW.value
                else "A reviewer accepted the problems. All other checks passed."
            )
        else:
            action = DecisionAction.ESCALATE
            reason = "The recommendation does not fit the check results. A reviewer has to decide."
            conflicts.append("The agent recommendation was not supportable from the deterministic policy result.")

        # Said first whatever else blocks the invoice: linking or correcting it is not the next step.
        if any(check.code == "screening_flagged" for check in non_overridable_blockers):
            reason = FLAGGED_REASON

        material_check_count = sum(1 for check in checks if check.passed)
        if material_check_count == len(checks):
            level, basis = (
                "HIGH",
                "All recorded deterministic checks passed; this is a qualitative evidence-coverage label, not a probability.",
            )
        elif material_check_count >= len(checks) * 0.7:
            level, basis = (
                "MEDIUM",
                "Most checks passed, but one or more recorded evidence gaps or human-review checks remain; not a probability.",
            )
        else:
            level, basis = "LOW", "Material evidence is missing or conflicting; not a probability."

        unique_refs = {item.id: item for item in refs}
        return Decision(
            action=action,
            reason=reason,
            evidence=tuple(unique_refs.values()),
            missing_evidence=tuple(dict.fromkeys(missing)),
            conflicts=tuple(dict.fromkeys(conflicts)),
            confidence=ConfidenceAssessment(level, basis),
            checks=tuple(checks),
            evidence_hash=evidence_hash,
            review_hash=review_hash,
            approvals_needed=needed,
            policy_version=self.settings.policy_version,
            advisory={
                "decided_by": recommendation.decided_by,
                "action": recommendation.action,
                "fast_path_action": recommendation.fast_path_action,
                "confidence": recommendation.confidence,
                "rationale": recommendation.rationale,
                "material_claims": list(recommendation.material_claims),
                "observation_codes": list(recommendation.observation_codes),
                "evidence_used": list(recommendation.evidence_used),
                "deliberations": [dict(item) for item in recommendation.deliberations],
            },
        )
