from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

USDC_DECIMALS = 6
USDC_SCALE = 10**USDC_DECIMALS
ARC_TESTNET_CHAIN_ID = 5_042_002
ARC_TESTNET_USDC = "0x3600000000000000000000000000000000000000"
ARC_TESTNET_EXPLORER = "https://testnet.arcscan.app"


@dataclass(frozen=True)
class ArcNetwork:
    """One Arc network: what a payment is signed for, where it is sent, and how it is shown.

    A permit, a guard and a ledger reference are each bound to exactly one of these, so a record
    made on testnet can never be read as a mainnet payment or the reverse.
    """

    name: str
    label: str
    chain_id: int
    rpc_url: str
    usdc: str
    explorer: str
    circle_blockchain: str
    """The blockchain name Circle's Wallets API uses for this network."""

    reference_prefix: str
    """Prefix of the payment reference written to the accounting system."""


ARC_TESTNET = ArcNetwork(
    name="testnet",
    label="Arc Testnet",
    chain_id=ARC_TESTNET_CHAIN_ID,
    rpc_url="https://rpc.testnet.arc.io",
    usdc=ARC_TESTNET_USDC,
    explorer=ARC_TESTNET_EXPLORER,
    circle_blockchain="ARC-TESTNET",
    reference_prefix="ARC-TESTNET",
)

ARC_MAINNET = ArcNetwork(
    name="mainnet",
    label="Arc mainnet",
    chain_id=5_042,
    rpc_url="https://rpc.mainnet.arc.io",
    # The USDC ERC-20 interface has the same address on both networks.
    usdc="0x3600000000000000000000000000000000000000",
    explorer="https://explorer.arc.io",
    circle_blockchain="ARC",
    reference_prefix="ARC",
)

ARC_NETWORKS = {network.name: network for network in (ARC_TESTNET, ARC_MAINNET)}


def arc_network(name: str) -> ArcNetwork:
    """The network a deployment is configured for. An unknown name is a configuration error."""
    try:
        return ARC_NETWORKS[name]
    except KeyError as exc:
        raise ValueError(f"unknown Arc network {name!r}; expected one of {sorted(ARC_NETWORKS)}") from exc


def network_for_chain_id(chain_id: int | None) -> ArcNetwork | None:
    try:
        wanted = int(chain_id) if chain_id is not None else None
    except (TypeError, ValueError):
        return None
    return next((network for network in ARC_NETWORKS.values() if network.chain_id == wanted), None)


def explorer_tx_url(chain_id: int | None, transaction_hash: str | None) -> str | None:
    """The explorer page for a transaction on the chain its permit was signed for, or None."""
    network = network_for_chain_id(chain_id)
    return f"{network.explorer}/tx/{transaction_hash}" if network and transaction_hash else None


def network_label(chain_id: int | None) -> str:
    network = network_for_chain_id(chain_id)
    return network.label if network else f"chain {chain_id}"


#: Accounting states in which a payable may be paid. One definition, three readers: the
#: deterministic policy, the advisory agent, and the connector's own discovery, so discovery
#: cannot surface something the policy would refuse on its state alone. A partly paid invoice is
#: not listed: the workflow pays an invoice's full amount, so a smaller balance is a block.
PAYABLE_INVOICE_STATUSES = frozenset({"SUBMITTED", "UNPAID", "OVERDUE"})


def is_evm_address(value: str | None) -> bool:
    # Matched as text, because int() also reads underscores between the digits.
    return value is not None and re.fullmatch(r"0x[0-9a-fA-F]{40}", value) is not None and int(value, 16) != 0


def retry_backoff_seconds(attempts: int, *, base: int = 60, cap: int = 3600) -> int:
    """How long to wait before retrying something that has failed `attempts` times.

    Deterministic on purpose: no jitter, so a test can assert the schedule and an operator can read
    it off the record. A misconfigured accounting system should stop filling the log every pass, and
    it should still be retried, because configuration gets fixed.
    """
    if attempts <= 0:
        return 0
    return int(min(base * (2 ** (attempts - 1)), cap))


def utcnow() -> datetime:
    return datetime.now(UTC)


def recorded_moment(value: object) -> datetime | None:
    """A recorded time, or None if the text is not one or does not say which zone it is in."""
    try:
        moment = datetime.fromisoformat(str(value).strip())
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def local_day(value: object) -> date | None:
    """The day a recorded moment fell on in the calendar `date.today()` uses, or None if it is not a date.

    Moments are stored in UTC, and due dates, windows and ledger entries are days on the local calendar.
    Taking the day straight from the UTC text is wrong for part of every day outside UTC. A value without
    an offset is already local.
    """
    try:
        moment = datetime.fromisoformat(str(value).strip())
        return (moment.astimezone() if moment.tzinfo else moment).date()
    except (ValueError, OverflowError):
        # The first and last representable days have no neighbour to move to in another time zone.
        return None


def usdc_to_units(value: Decimal | str | int) -> int:
    amount = Decimal(str(value))
    scaled = amount * USDC_SCALE
    if scaled != scaled.to_integral_value():
        raise ValueError("USDC amounts support at most 6 decimal places")
    if scaled <= 0:
        raise ValueError("USDC amount must be positive")
    return int(scaled)


def units_to_usdc(value: int) -> str:
    return f"{Decimal(value) / USDC_SCALE:.6f}".rstrip("0").rstrip(".") or "0"


class DecisionAction(StrEnum):
    PAY_NOW = "PAY_NOW"
    WAIT = "WAIT"
    HOLD = "HOLD"
    ESCALATE = "ESCALATE"


class WorkflowState(StrEnum):
    RECEIVED = "RECEIVED"
    EVIDENCE_CHECKING = "EVIDENCE_CHECKING"
    ELIGIBLE = "ELIGIBLE"
    WAITING = "WAITING"
    HELD = "HELD"
    ESCALATED = "ESCALATED"
    AUTHORIZED = "AUTHORIZED"
    SUBMITTED = "SUBMITTED"
    CONFIRMED = "CONFIRMED"
    ERP_PENDING = "ERP_PENDING"
    ERP_RECORDED = "ERP_RECORDED"
    FAILED = "FAILED"
    NEEDS_RECONCILIATION = "NEEDS_RECONCILIATION"


class ScreeningStatus(StrEnum):
    CLEAR = "CLEAR"
    FLAGGED = "FLAGGED"
    UNAVAILABLE = "UNAVAILABLE"
    INCONCLUSIVE = "INCONCLUSIVE"


#: The contract address in the permit of every simulated payment. No contract can be there: it is a built-in address.
SIMULATED_GUARD = "0x0000000000000000000000000000000000000002"


def is_simulated(payment: dict | None) -> bool:
    """Whether this payment was simulated. The settings can't tell: they may have changed since it was made."""
    permit = (payment or {}).get("permit") or {}
    return str(permit.get("guard_address") or "").lower() == SIMULATED_GUARD


#: A provider answers NOT_FOUND with this when `may_send` said no right before the payment itself.
PAYMENTS_STOPPED = "PAYMENTS_STOPPED"


class PaymentStatus(StrEnum):
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"
    UNCERTAIN = "UNCERTAIN"
    NOT_FOUND = "NOT_FOUND"


@dataclass(frozen=True)
class InvoiceLine:
    item_code: str
    quantity: str
    amount_units: int
    purchase_order_line_id: str | None = None
    receipt_line_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class InvoiceRecord:
    id: str
    supplier_id: str
    invoice_number: str
    invoice_date: date
    due_date: date
    amount_units: int
    currency: str
    invoice_payee_address: str | None
    lines: tuple[InvoiceLine, ...] = ()
    purchase_invoice_id: str | None = None
    purchase_order_ids: tuple[str, ...] = ()
    receipt_ids: tuple[str, ...] = ()
    discount_percent: str | None = None
    discount_deadline: date | None = None
    payment_terms: str | None = None
    source_text_hash: str | None = None
    source_document_hash: str | None = None
    source_text: str | None = None
    """Raw captured text (for example OCR output). Untrusted: never a destination or an amount,
    and passed to a deliberating layer only as explicitly-labelled data."""
    created_at: datetime = field(default_factory=utcnow)


@dataclass(frozen=True)
class SupplierRecord:
    id: str
    name: str
    approved_wallet: str | None
    wallet_verified: bool
    wallet_version: str
    screening: ScreeningStatus = ScreeningStatus.UNAVAILABLE
    erp_supplier_id: str | None = None
    payment_blocked: bool = False
    """True when the accounting system itself blocks this supplier.

    A supplier on hold or disabled in the ERP is a decision a finance team already made, so it is
    read as evidence and never as something this system or a reviewer can override.
    """
    blocked_reason: str | None = None


@dataclass(frozen=True)
class PurchaseOrderLine:
    id: str
    item_code: str
    quantity: str
    amount_units: int


@dataclass(frozen=True)
class PurchaseOrderEvidence:
    id: str
    supplier_id: str
    status: str
    lines: tuple[PurchaseOrderLine, ...]


@dataclass(frozen=True)
class ReceiptLine:
    id: str
    item_code: str
    quantity: str
    purchase_order_line_id: str | None


@dataclass(frozen=True)
class ReceiptEvidence:
    id: str
    supplier_id: str
    status: str
    lines: tuple[ReceiptLine, ...]


@dataclass(frozen=True)
class TreasurySnapshot:
    balance_units: int
    captured_at: datetime
    evidence_id: str
    source: str


@dataclass(frozen=True)
class AccountingEvidence:
    supplier: SupplierRecord | None
    purchase_orders: tuple[PurchaseOrderEvidence, ...]
    receipts: tuple[ReceiptEvidence, ...]
    duplicate_invoice_id: str | None
    invoice_status: str = "SUBMITTED"
    screening: ScreeningStatus = ScreeningStatus.UNAVAILABLE
    invoice_linked: bool = False
    """True only when the connector produced a real accounting payable for this invoice.

    A captured invoice that has not been matched to an ERPNext payable record is never
    payable; the policy reports that as an explicit link step rather than a mismatch.
    """
    source_invoice_amount_units: int | None = None
    source_invoice_currency: str | None = None
    source_invoice_number: str | None = None
    source_supplier_id: str | None = None
    source_invoice_id: str | None = None
    source_invoice_lines: tuple[InvoiceLine, ...] = ()
    corrects_invoice_ids: tuple[str, ...] = ()
    """The cancelled bills this one replaces, if it is a corrected copy. Only read when a bill is imported."""


@dataclass(frozen=True)
class SettledPayment:
    """One settled payment for a supplier, already in settlement USDC."""

    invoice_id: str
    supplier_id: str
    amount_units: int
    settled_on: date
    recipient: str | None = None
    #: When it was authorized, which orders payments. The time they settled cannot: a confirmation found late
    #: is recorded late. None on payments made before this was stored.
    authorized_at: datetime | None = None


@dataclass(frozen=True)
class RecentPayment:
    """One payment that was sent or can still go out, for the limits on a supplier and a day."""

    supplier_id: str
    recipient: str | None
    amount_units: int
    at: datetime
    reviewed: bool
    """A reviewer accepted the invoice, so the amount did not go out unseen."""


@dataclass(frozen=True)
class InvoiceHistory:
    """Other recorded invoices and this supplier's settlements, read before evaluation.

    The duplicate and amount checks compare the invoice with records the store already holds,
    never with anything the invoice or a model says about itself. An empty history is a fact:
    the policy reports insufficient history instead of inventing a comparison.
    """

    other_invoices: tuple[InvoiceRecord, ...] = ()
    settled_payments: tuple[SettledPayment, ...] = ()
    other_invoice_states: tuple[tuple[str, str], ...] = ()
    recent_payments: tuple[RecentPayment, ...] = ()


@dataclass(frozen=True)
class EvidenceRef:
    id: str
    source: str
    field: str
    value: str | None = None


@dataclass(frozen=True)
class PolicyCheck:
    code: str
    passed: bool
    detail: str
    evidence_refs: tuple[str, ...] = ()
    requires_human: bool = False
    overridable: bool = False


@dataclass(frozen=True)
class ConfidenceAssessment:
    level: str
    basis: str


@dataclass(frozen=True)
class Decision:
    action: DecisionAction
    reason: str
    evidence: tuple[EvidenceRef, ...]
    missing_evidence: tuple[str, ...]
    conflicts: tuple[str, ...]
    confidence: ConfidenceAssessment
    checks: tuple[PolicyCheck, ...]
    evidence_hash: str
    policy_version: str
    evaluated_at: datetime = field(default_factory=utcnow)
    advisory: dict[str, Any] = field(default_factory=dict)
    """Which advisory layer produced the recommendation, and on what basis. Recorded for the
    audit; it has no authority over the decision itself."""
    review_hash: str = ""
    """The evidence hash without the treasury balance. A human approval is bound to this."""
    approvals_needed: int = 1
    """How many different reviewers it takes, counting what the supplier already got this week."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.value,
            "reason": self.reason,
            "evidence": [asdict(item) for item in self.evidence],
            "missing_evidence": list(self.missing_evidence),
            "conflicts": list(self.conflicts),
            "confidence": asdict(self.confidence),
            "policy_checks": [asdict(check) for check in self.checks],
            "evidence_hash": self.evidence_hash,
            "review_hash": self.review_hash,
            "approvals_needed": self.approvals_needed,
            "policy_version": self.policy_version,
            "evaluated_at": self.evaluated_at.isoformat(),
            "advisory": self.advisory,
        }


@dataclass(frozen=True)
class HumanApproval:
    reviewer: str
    approved: bool
    note: str
    acknowledged_checks: tuple[str, ...]
    created_at: datetime = field(default_factory=utcnow)


@dataclass(frozen=True)
class PaymentPermit:
    payer: str
    token: str
    recipient: str
    amount_units: int
    evidence_hash: str
    payment_id: str
    expiry: int
    chain_id: int
    guard_address: str

    def as_message(self) -> dict[str, Any]:
        return {
            "payer": self.payer,
            "token": self.token,
            "recipient": self.recipient,
            "amount": self.amount_units,
            "evidenceHash": self.evidence_hash,
            "paymentId": self.payment_id,
            "expiry": self.expiry,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "payer": self.payer,
            "token": self.token,
            "recipient": self.recipient,
            "amount_units": self.amount_units,
            "evidence_hash": self.evidence_hash,
            "payment_id": self.payment_id,
            "expiry": self.expiry,
            "chain_id": self.chain_id,
            "guard_address": self.guard_address,
        }


@dataclass(frozen=True)
class PaymentSubmission:
    status: PaymentStatus
    transaction_hash: str | None = None
    provider_transaction_id: str | None = None
    fee_units: int | None = None
    failure_code: str | None = None
    fee_breakdown: dict[str, int] | None = None
    """Measured fee per on-chain stage of this payment.

    A payment is one operation, ``guard``. Records from before PaymentVault can also have the operations that set
    an allowance (``approve``, ``approve_reset``), and every one of them cost gas that this deployment absorbed.
    ``fee_units`` is their sum, so the ledger books the whole cost, and this records where it went
    so an accountant can reconcile the total against the individual transactions.
    """


def add_operation_fee(breakdown: dict[str, int], stage: str, fee_units: int | None) -> dict[str, int]:
    """Record one operation's measured fee, summing repeats of the same stage."""
    if fee_units is None:
        return breakdown
    breakdown[stage] = breakdown.get(stage, 0) + int(fee_units)
    return breakdown


@dataclass(frozen=True)
class ERPWriteResult:
    payment_entry_id: str
    docstatus: int
    already_existed: bool = False


def shown_amounts(invoice: InvoiceRecord, usdc_units: int | None) -> dict[str, Any]:
    """An invoice's own amount, and what it is in USDC. Null in USDC means that no exchange rate is set for it."""
    return {
        "amount": units_to_usdc(invoice.amount_units),
        "currency": invoice.currency.upper(),
        "amount_usdc": units_to_usdc(usdc_units) if usdc_units is not None else None,
    }


def parse_date(value: str) -> date:
    return date.fromisoformat(value)


def serialize_evidence_refs(refs: tuple[EvidenceRef, ...] | list[EvidenceRef]) -> list[dict[str, Any]]:
    return [asdict(ref) for ref in refs]
