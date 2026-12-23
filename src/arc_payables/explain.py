"""Plain words for everything the system says, so no one has to decode it.

The policy writes machine-readable reasons. Reviews, audits and hackathon judges are people.
This module is the mapping between the two: one short line of plain language for every workflow
state, decision, check, attention item, payment outcome, guard rejection, and setup requirement,
plus what to do next. The codes stay where they are for machines. The words live here.

It also carries CONCEPTS: the domain terms themselves, written for a reader who has never held a
stablecoin. Those lines are not about a code the service can return, they are about the words the
console puts on screen, and they live here because a wrong definition misleads exactly as a wrong
explanation does.

Nothing here changes a decision. A wrong explanation here misleads exactly as a wrong sentence in
the README does, so keep each line short, concrete, and in the same plain style as everything else.
"""

from __future__ import annotations

from typing import Any


def _row(plain: str, action: str | None = None) -> dict[str, Any]:
    return {"plain": plain, "action": action}


#: Every workflow state an invoice can be in.
STATES: dict[str, dict[str, Any]] = {
    "RECEIVED": _row("Just captured. Nothing has been checked yet."),
    "EVIDENCE_CHECKING": _row("The agent is checking this against the accounting books right now."),
    "ELIGIBLE": _row("Cleared for payment. Nothing is blocking it.", "Pay it, or let the worker pay it."),
    "WAITING": _row("Not due yet, or only worth paying later. Waiting is a decision, not an oversight."),
    "HELD": _row(
        "Held: a check failed that no approval can clear, or a reviewer rejected it. The agent will not pay it.",
        "Open the invoice and follow its next action.",
    ),
    "ESCALATED": _row(
        "Stopped for a human. One or more checks need a person to clear them.",
        "Follow the next action on the invoice. A reviewer can acknowledge checks only when nothing else blocks it.",
    ),
    "AUTHORIZED": _row("The permit is signed and the payment is authorised, but not yet sent."),
    "SUBMITTED": _row("Sent to the payment provider and waiting for confirmation."),
    "CONFIRMED": _row("The provider reports a confirmed settlement. In mock mode, no on-chain funds move."),
    "ERP_PENDING": _row("Settled, but the accounting books have not accepted it yet."),
    "ERP_RECORDED": _row("Done. Settlement and ledger writeback are recorded. In mock mode, both are simulated."),
    "FAILED": _row(
        "The payment failed and the agent stopped. It will not retry on its own.",
        "Read the failure code, fix the cause, and act.",
    ),
    "NEEDS_RECONCILIATION": _row(
        "The result is uncertain, so the agent refuses to assume anything about the money.",
        "Ask the chain what really happened, then write back the result by hand.",
    ),
}

#: Every decision the policy can reach.
DECISIONS: dict[str, dict[str, Any]] = {
    "PAY_NOW": _row("Pay this. Every check passed.", "Pay it, or let the autopay worker pay it."),
    "WAIT": _row("Do nothing yet. It is not due, or paying early is not worth it."),
    "HOLD": _row(
        "Hold it. A check failed that approval cannot clear, so the agent must not pay it.",
        "Open the invoice and follow its next action.",
    ),
    "ESCALATE": _row(
        "Needs a human before anything else happens.",
        "Open the invoice and follow its next action. A reviewer can acknowledge checks only when nothing else blocks it.",
    ),
}

#: Every policy check: what it confirms, and what to do when it fails. The console shows these next
#: to a failed check, so the plain line must read true whatever the result.
CHECKS: dict[str, dict[str, Any]] = {
    "invoice_payable": _row(
        "Checks the accounting books show this invoice as owed, not paid or cancelled.",
        "The books do not show a submitted, outstanding Purchase Invoice for it. It may be a draft, paid, cancelled, for another company, or not linked yet.",
    ),
    "accounting_invoice_match": _row(
        "Checks the invoice's amount, currency, supplier and lines match the payable in the accounting system.",
        "Correct the Purchase Invoice in the accounting system. A reviewer cannot accept a mismatch.",
    ),
    "erp_link_required": _row(
        "Checks this invoice is linked to a payable in the accounting system, which sets the amount and destination.",
        "Link it to its ERPNext Purchase Invoice from this page, then evaluate again.",
    ),
    "duplicate_invoice": _row("Checks this invoice number appears only once, so one bill is not paid twice."),
    "supplier_record": _row(
        "Checks the supplier exists in the accounting books, so the destination comes from a record you verified.",
        "Review the supplier in ERPNext, not the invoice.",
    ),
    "supplier_blocked": _row(
        "The accounting system itself blocked this supplier. A finance team already made this call.",
        "Clear the hold or disabled state in the accounting system. Nothing here can override it.",
    ),
    "invoice_line_total": _row(
        "Checks the line items add up to the billed total.",
        "Correct the lines or the total in the accounting system, or have a reviewer accept the difference.",
    ),
    "purchase_order_match": _row(
        "Checks a purchase order for the same supplier covers what was billed.",
        "Correct the purchase order or the invoice lines, or have a reviewer accept the difference.",
    ),
    "missing_purchase_order": _row(
        "No purchase order supports this invoice. Without one, there is no proof anyone approved the spend.",
        "Link one, or have a human waive it explicitly.",
    ),
    "receipt_match": _row(
        "Checks the goods were received in the invoiced quantities.",
        "Record the missing receipt, or have a reviewer accept the difference.",
    ),
    "missing_receipt": _row(
        "No goods receipt covers these lines. Nothing has proven this arrived.",
        "Record the receipt, or have a human waive it explicitly.",
    ),
    "settlement_currency": _row(
        "Checks the invoice is payable in USDC, so no exchange rate has to be guessed.",
        "A foreign currency needs explicit rate configuration first.",
    ),
    "payee_mismatch": _row(
        "The address on the invoice is not where the money would go. Only the trusted supplier record decides the destination.",
        "If you still want to pay: acknowledge this check, after confirming the supplier record is right.",
    ),
    "wallet_unverified": _row(
        "Nobody has verified the supplier wallet yet. Money stops here until they do; verification means a human confirmed the address belongs to the supplier.",
        "Tick the wallet verified box in ERPNext. That is the one step the tooling never does for you, and a reviewer cannot accept an unverified wallet instead.",
    ),
    "address_screening": _row(
        "Checks the counterparty against sanctions and watchlist screening.",
        "The risk tier shrinks what may be paid, or a human reviews.",
    ),
    "screening_flagged": _row(
        "A sanctions or watchlist list names this counterparty.",
        "Do not pay while this match stands. Investigate it against the original source list. "
        "Only a deployment that allows it lets a reviewer accept a false positive.",
    ),
    "screening_ambiguous": _row(
        "Screening could not decide whether this counterparty is on a list.",
        "Look at the possible match, then have a reviewer decide.",
    ),
    "screening_unavailable": _row(
        "Screening gave no result for this counterparty, so nobody can say it cleared.",
        "If a screening provider is configured, check its connection and evaluate again. Otherwise configure one, or have a reviewer decide.",
    ),
    "amount_limit": _row(
        "Checks the amount is within the automatic limit for this counterparty's risk tier. Above it, a person decides.",
        "A reviewer approves the payment or leaves it held.",
    ),
    "cash_reserve": _row(
        "Checks that paying leaves the configured treasury reserve untouched.",
        "Wait for inflows, or have a reviewer accept paying into the reserve.",
    ),
    "treasury_fresh": _row(
        "Checks the treasury balance was read recently, not hours ago.",
        "Refresh the balance and evaluate again.",
    ),
    "payment_timing": _row(
        "Checks now is a sensible time to pay: due soon, or an early-payment discount makes paying early worth it.",
        "Nothing is wrong with the records. The invoice is not due yet, and paying early earns no discount.",
    ),
    "early_discount": _row("Checks whether an early-payment discount applies, and prices it into the timing."),
    "duplicate_number_same_supplier": _row(
        "This supplier already has an invoice with this number. Paying both would pay one bill twice.",
        "Open the matching Purchase Invoice, then cancel or correct the duplicate. A reviewer cannot clear this.",
    ),
    "supplier_record_changed": _row(
        "The supplier record was edited recently. A changed payout address is how redirected payments often start, but this check cannot tell which field changed.",
        "Confirm the change with the supplier by a channel you already trust, then acknowledge.",
    ),
    "supplier_wallet_changed": _row(
        "The supplier's payout wallet is not the one they were last paid at. Changed payment details are the most common way supplier payments are redirected.",
        "Confirm the new wallet with the supplier through a channel you already trust, then acknowledge.",
    ),
    "amount_outlier": _row(
        "The amount is far above what this supplier has been paid before.",
        "Check the invoice against its purchase order, then acknowledge if it is right.",
    ),
    "duplicate_number_other_supplier": _row("Another supplier used this invoice number. This is a note, not a block."),
    "similar_amount_recent": _row(
        "A recent invoice from this supplier has a similar amount. This is a note, not a block."
    ),
    "history_insufficient": _row(
        "Too few past payments to compare this amount. No amount check ran, and nothing was blocked."
    ),
}

#: Every screening status, with what it means for payment.
SCREENING: dict[str, dict[str, Any]] = {
    "CLEAR": _row("The counterparty cleared sanctions and watchlist screening."),
    "INCONCLUSIVE": _row(
        "Screening could not decide. The counterparty is allowed less, not blocked.",
        "It may be paid up to a quarter of the automatic limit, or wait for a human.",
    ),
    "UNAVAILABLE": _row(
        "Screening never ran, so nobody can say it cleared. Treated like an unclear result, and the service reports it as screening_unavailable.",
        "Configure a screening provider, or wait for a human.",
    ),
    "FLAGGED": _row(
        "A sanctions or watchlist list names this counterparty. Payment stops here.",
        "Do not pay. Investigate against the original source list.",
    ),
}

#: Every attention item the operator console can show.
ATTENTION: dict[str, dict[str, Any]] = {
    "invoice_escalated": _row(
        "A policy check needs a human decision.",
        "Open the invoice and follow its next action. A reviewer can acknowledge checks only when nothing else blocks it.",
    ),
    "invoice_held": _row(
        "Held: a check failed that no approval can clear, or a reviewer rejected it.",
        "Open the invoice and follow its next action.",
    ),
    "invoice_needs_reconciliation": _row(
        "An uncertain settlement needs a person to resolve it. The money may have moved.",
        "Ask the chain what really happened, then write back the result by hand. Never resend it.",
    ),
    "invoice_failed": _row(
        "A payment attempt failed and the agent stopped.", "Read the failure code and fix the cause."
    ),
    "settlements_unconfirmed": _row(
        "A settlement nobody confirmed. The chain has the answer; our record does not.",
        "Wait for confirmation, or reconcile. Never resend an uncertain payment.",
    ),
    "payments_not_in_ledger": _row(
        "Confirmed money that the books have not accepted. The supplier was paid; the paperwork is behind.",
        "Read the attempt count and error. Retry the writeback, which is idempotent and cannot move money twice.",
    ),
    "audit_chain_broken": _row(
        "The signed history no longer verifies. Stop: the record of what happened cannot be trusted.",
        "Stop payment operations, preserve the database, and investigate before resuming.",
    ),
    "reserve_breached": _row(
        "The treasury is below the configured reserve floor. Policy refused the payment on purpose.",
        "Fund the treasury, or lower the floor as a stated decision.",
    ),
    "treasury_unreadable": _row(
        "The treasury balance could not be read, so coverage is unknown and nothing is decided.",
        "Check the provider connection, then re-run.",
    ),
    "guard_paused": _row(
        "The payment guard is paused, so no payment can settle. Pausing moves no money in either direction.",
        "Unpause through the operator address if that was your call; otherwise find out whose it was.",
    ),
    "screenings_due": _row(
        "A counterparty with open invoices is past its screening cadence. Its tier may be stale.",
        "Run the re-screen, then read any tier changes.",
    ),
    "worker_failing": _row(
        "The background loop is not finishing its passes. An operator who trusts a quiet worker is worse off than one with none.",
        "Read the latest pass steps, fix the fault, and confirm the next pass finishes.",
    ),
    "worker_never_ran": _row(
        "No worker pass has ever been recorded, so nothing is being finished automatically.",
        "Start the worker, or run one pass by hand to see what it does.",
    ),
}

#: Every payment outcome the audit report can carry.
OUTCOMES: dict[str, dict[str, Any]] = {
    "settled_and_recorded": _row("Settlement and ledger writeback are recorded. In mock mode, both are simulated."),
    "settled_not_recorded": _row(
        "The money moved. The ledger has not accepted it yet, so the paperwork is behind.",
        "Read the ledger error below. Writing back is idempotent and cannot move money twice.",
    ),
    "in_flight": _row("Sent and waiting for confirmation. A submitted payment is neither success nor failure."),
    "unconfirmed": _row(
        "The result is unknown, so nobody may assume anything about the money.",
        "Reconcile against the chain, never resend it.",
    ),
    "failed": _row(
        "The payment did not go through. The reason below says why, and the agent stopped rather than guessing.",
        "Fix the cause named in the reason, then act.",
    ),
    "rejected": _row(
        "The permit expired before it settled. Expired approvals do not come back.",
        "A person decides whether this is paid again.",
    ),
    "not_attempted": _row("Nothing happened yet. No payment has been authorized for this invoice."),
}

#: Every settlement confirmation status the payment row can carry.
CONFIRMATIONS: dict[str, dict[str, Any]] = {
    "CONFIRMED": _row("The provider reports settlement confirmation. Mock mode simulates this result."),
    "PENDING": _row("Submitted and waiting for provider confirmation."),
    "UNCERTAIN": _row(
        "Nobody knows the result. Treated as if the money moved, until proven otherwise.",
        "Reconcile, never resend.",
    ),
    "UNAVAILABLE": _row(
        "The provider could not be asked. Our record says nothing about the money.",
        "Try again when the provider is reachable.",
    ),
    "FAILED": _row(
        "The settlement failed. The agent stopped and will not retry on its own.",
        "Once the failed permit has expired, evaluate again and authorize a new attempt.",
    ),
    "HASH_MISSING": _row(
        "Confirmed, but the hash is missing from the record, so the Explorer link cannot be built.",
        "Reconcile the provider transaction and repair the record.",
    ),
    "EXPIRED_NO_RETRY": _row(
        "The permit expired before settlement. Expired approvals do not come back.",
        "The worker closes it as failed once the expiry margin passes; then a new attempt can be authorized.",
    ),
    "SUBMITTING": _row("Being handed to the provider right now."),
    "NOT_SUBMITTED": _row("Authorized, but not yet handed to the provider."),
}

#: Every step of a worker pass.
STEPS: dict[str, dict[str, Any]] = {
    "reconcile": _row(
        "Asks the chain again about settlements whose confirmation never arrived, or could not be read at the time."
    ),
    "writeback": _row("Finishes confirmed payments the ledger has not accepted yet, fee entry included."),
    "intake": _row(
        "Reads what the ledger still owes, captures what nobody imported, evaluates it, and re-evaluates anything it parked until a due date."
    ),
    "autopay": _row("Pays only what policy already authorized. Never approves anything."),
    "rescreen": _row("Re-screens counterparties past their cadence and moves their risk tier."),
    "observe": _row("Reads the treasury balance, the reserve headroom and the guard's budgets. Writes nothing."),
}

#: Why a settled payment is not in the books yet. An adapter can also report a code of its own, and
#: the console says it has no words for that rather than inventing any.
WRITEBACK: dict[str, dict[str, Any]] = {
    "NETWORK_FEE_UNAVAILABLE": _row(
        "The provider could not name the network fee when the payment settled, so there was nothing to book the fee against. The money moved; only the paperwork is behind.",
        "Nothing needs doing by hand. The worker asks the provider again and books the fee as soon as it can answer.",
    ),
    "ACCOUNTING_MAPPING_INCOMPLETE": _row(
        "The ledger connection is not fully configured, so the writeback was refused rather than half done.",
        "Complete the accounting settings, then retry the writeback from the invoice. Retrying it as it stands would refuse again.",
    ),
}

#: How a worker pass itself ended. A pass outcome is not a payment outcome: "failed" here means
#: the loop stopped, not that money did not move, and the two must not be read as the same word.
PASSES: dict[str, dict[str, Any]] = {
    "ok": _row("Every step finished. Nothing was left half done."),
    "degraded": _row(
        "A step did not finish, so part of the work did not happen this time. The loop carried on.",
        "Open the step that needs attention below, fix the cause, and confirm the next pass is clean.",
    ),
    "failed": _row(
        "The pass stopped early, so nothing after the stop was attempted.",
        "Read the stop reason, fix the cause, and run a pass again.",
    ),
}

#: Every alert a pass can raise.
ALERTS: dict[str, dict[str, Any]] = {
    "worker_failing": _row(
        "Passes in a row did not finish cleanly. One degraded pass is noise; a run of them means the loop is not doing its job."
    ),
    "audit_chain_broken": _row(
        "The audit chain no longer verifies. This outranks everything else here, because if the record cannot be trusted, nothing downstream of it can be either."
    ),
    "reserve_breached": _row("The treasury is below the configured reserve floor."),
    "settlements_unconfirmed": _row("Settlements that have not been confirmed."),
    "payments_not_in_ledger": _row("Confirmed payments that are not in the ledger."),
    "exception_case": _row(
        "A case file lists the records to correct.",
        "Open the invoice and work the case.",
    ),
}

#: The frequently misunderstood consequences, in plain questions.
GUARD: dict[str, dict[str, Any]] = {
    "caps": _row("The guard enforces three hard budgets: per payment, per time window, and per recipient per window."),
    "immutable": _row(
        "The budget cannot be raised or lowered in place. A new budget is a new deployment, which keeps temporary pressure from becoming a permanent limit."
    ),
    "refund": _row(
        "Returning funds does not restore a spent allowance. The allowance counts payments made, not money currently held.",
        "When a recipient's allowance is spent, pay a different recipient or wait for the window to roll.",
    ),
    "permit": _row(
        "A payment authorization names its payer, token, recipient, amount, evidence hash and expiry, and the guard refuses anything outside them."
    ),
    "pauser": _row("A separate address can freeze and unfreeze payments. It cannot move, redirect or resize anything."),
}

#: Setup states, for the settings a deployment can be missing.
SETUP: dict[str, dict[str, Any]] = {
    "set": _row("Present and used."),
    "missing": _row("Not configured. Whatever the description says it breaks stays broken until this is set."),
    "demo_default": _row(
        "Still carrying the value shipped as a demo example. Worked examples are not recommendations.",
        "Set a value this business actually means before a live run.",
    ),
    "not_needed": _row("Not required with the providers currently selected. Nothing to do."),
    "off": _row(
        "Not set, so what it enables is switched off. The deployment runs without it.",
        "Set it when you want what the description says breaks without it.",
    ),
}

#: Risk tiers, with why unclear is not the same as bad.
TIERS: dict[str, dict[str, Any]] = {
    "low": _row("Screened clear. Pays unattended up to the full automatic limit."),
    "medium": _row(
        "Unclear, not forbidden. Pays unattended at a quarter of the automatic limit when configured that way, otherwise needs a human.",
        "An unclear result buys a smaller payment, never an automatic pass.",
    ),
    "high": _row("Flagged. Pays nothing unattended and, by default, nothing even with a reviewer."),
}

#: The domain terms, for an operator who has never used a stablecoin. Each line has to stand on its
#: own inside a tooltip, because the reader is mid-sentence on another screen when they meet it, and
#: the console shows nothing rather than guessing when a key here is absent.
CONCEPTS: dict[str, dict[str, Any]] = {
    "usdc": _row(
        "USDC is a digital dollar. One USDC is meant to be worth one US dollar, and it moves over a blockchain instead of through a bank.",
        "This system pays and is paid in USDC only, so no exchange rate is ever guessed at payment time.",
    ),
    "stablecoin": _row(
        "A token whose price is designed to stay steady, usually pinned to a national currency. USDC is one, pinned to the US dollar.",
        "A steady price is what makes it usable for paying bills rather than for trading.",
    ),
    "wallet": _row(
        "An address that can hold and receive tokens. Whoever holds the matching key controls the money at that address.",
        "The only destination this system pays is a supplier wallet that a human verified. An invoice cannot name one.",
    ),
    "testnet": _row(
        "A practice copy of a blockchain. The tokens on it are for testing and are worth nothing.",
        "Live-provider runs use Arc Testnet by default. Mainnet needs ARC_NETWORK=mainnet and an explicit acknowledgement that the guard contract is unaudited. Mock mode makes no on-chain transfers.",
    ),
    "treasury": _row(
        "The pool of USDC this business pays from. It is one balance, not a budget per invoice.",
        "Treasury and risk shows the balance, what is due, and the date it stops covering what is due.",
    ),
    "reserve_floor": _row(
        "A balance the system refuses to spend below, so one unexpected bill cannot empty the account.",
        "A payment that would cross the floor is refused on purpose, and the refusal is reported rather than forced.",
    ),
    "guard": _row(
        "A separate contract on the chain that inspects every payment before it settles. It holds the hard budgets.",
        "Three caps apply: per payment, per time window, and per recipient per window. Changing a cap means deploying a new guard.",
    ),
    "policy_check": _row(
        "One rule that has to pass before money moves, such as the invoice being genuinely owed or the destination matching the verified supplier record.",
        "A failed check either stops the payment or hands it to a person, depending on the rule.",
    ),
    "escalation": _row(
        "The system declining to decide on its own and asking a person instead. It moves no money while it waits.",
        "Escalated invoices appear on Attention with the failing checks named.",
    ),
    "screening": _row(
        "Checking a counterparty against sanctions and watchlists before paying them.",
        "No result is not a clearance. Screening that never ran is treated as unclear, never as clear.",
    ),
    "tier": _row(
        "How much a counterparty may be paid without a human. A clear screening earns the full automatic limit.",
        "An unclear result earns a quarter of that limit. A flagged one earns nothing.",
    ),
    "network_fee": _row(
        "A small charge for writing a payment onto the blockchain. It goes to the network, not to the recipient.",
        "The fee is booked alongside the payment so the ledger and the chain agree on the cost.",
    ),
    "approval_token": _row(
        "The second credential a person supplies to approve something. The API key on its own is not enough.",
        "It is held in this browser tab only, and the service never stores it.",
    ),
    "ledger": _row(
        "The accounting system that keeps the books, here ERPNext. Money can move on the chain before the books catch up.",
        "A confirmed payment the books have not accepted is reported on Attention, never hidden.",
    ),
    "audit_chain": _row(
        "A record in which each entry is hashed together with the one before it, so editing or removing a past entry breaks the chain.",
        "If the chain stops verifying, the record of what happened cannot be trusted and payments should stop.",
    ),
}


#: Reasons an audit chain verification can fail.
AUDIT: dict[str, dict[str, Any]] = {
    "signature_is_not_from_the_configured_signer": _row(
        "Signature does not match the active policy signing authority.",
        "Verify that PERMIT_SIGNING_ADDRESS matches the signing key, or add rotated addresses to PERMIT_SIGNING_RETIRED_ADDRESSES.",
    ),
    "recorded_signer_is_not_the_configured_signer": _row(
        "Recorded signer address differs from the configured policy authority.",
        "Ensure historical rotated keys are explicitly listed in PERMIT_SIGNING_RETIRED_ADDRESSES.",
    ),
    "signature_is_missing": _row(
        "The entry has no signature, although every entry is signed when it is written.",
        "Someone may have changed the entry and removed the signature. Demo invoices added by arc-payables-seed in version 0.2.0 or earlier are unsigned too.",
    ),
    "entry_is_not_in_the_chain": _row(
        "The entry has no hash, although every entry gets one when it is written.",
        "The entry was added or changed outside the service. Check who can write to the database file.",
    ),
    "prev_hash_does_not_match_the_previous_entry": _row(
        "Hash link broken: previous entry hash does not match the preceding event.",
        "An intermediate record may have been deleted, reordered, or skipped. Inspect raw database events.",
    ),
    "entry_contents_do_not_match_its_hash": _row(
        "Digest mismatch: entry contents do not match the recorded hash.",
        "The event payload was modified after creation. Check database access logs for manual modifications.",
    ),
}


#: Every table this module publishes to the console, in the order they are served. The console's
#: test suite walks this list and fails if a table reaches no screen at all, which is how seven of
#: these sat served, tested and rendered nowhere until it existed.
PUBLISHED: tuple[str, ...] = (
    "STATES",
    "DECISIONS",
    "CHECKS",
    "SCREENING",
    "ATTENTION",
    "OUTCOMES",
    "CONFIRMATIONS",
    "STEPS",
    "PASSES",
    "ALERTS",
    "WRITEBACK",
    "GUARD",
    "SETUP",
    "TIERS",
    "CONCEPTS",
    "AUDIT",
)


def look_up(table: dict[str, dict[str, Any]], code: str) -> dict[str, Any]:
    """The plain words for one code, or a stated admission that no words were written."""
    entry = table.get(str(code or ""))
    if entry is None:
        return {
            "plain": f"No explanation was written for {code!r}. That is a documentation gap, not a verdict.",
            "action": None,
        }
    return {"plain": entry["plain"], "action": entry.get("action")}


def check_explanation(check: dict[str, Any]) -> dict[str, Any]:
    """Plain words for one policy check result, using the code the service already returned."""
    entry = look_up(CHECKS, check.get("code", ""))
    words = dict(entry)
    if not check.get("passed", True):
        fail_line = check.get("detail") or check.get("reason") or ""
        words["plain"] = f"{entry['plain']} Right now it is failing: {fail_line}" if fail_line else entry["plain"]
    return {**check, "explanation": words}
