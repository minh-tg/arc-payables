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
    "RECEIVED": _row("Not checked yet."),
    "EVIDENCE_CHECKING": _row("The checks are running."),
    "ELIGIBLE": _row("All checks passed.", "Pay it, or let the automatic run pay it."),
    "WAITING": _row("All other checks passed. It is not due yet."),
    "HELD": _row(
        "A check failed, or a reviewer rejected it. It will not be paid.", "Open the invoice. It shows the next step."
    ),
    "ESCALATED": _row("One or more checks need a person.", "Open the invoice. It shows the next step."),
    "AUTHORIZED": _row("Cleared for payment, but not sent yet."),
    "SUBMITTED": _row("Sent. Waiting for confirmation."),
    "CONFIRMED": _row("The payment is confirmed."),
    "ERP_PENDING": _row("The supplier is paid. The payment is not in the accounting system yet."),
    "ERP_RECORDED": _row("The supplier is paid and the payment is in the accounting system."),
    "FAILED": _row(
        "The payment failed. It is not tried again automatically.", "Read the error, fix the cause, and pay again."
    ),
    "NEEDS_RECONCILIATION": _row(
        "The checks could not run, or it is not clear whether a payment was sent.",
        "Open the invoice. It shows the next step. Do not pay it another way.",
    ),
}

#: Every decision the policy can reach.
DECISIONS: dict[str, dict[str, Any]] = {
    "PAY_NOW": _row("All checks passed.", "Pay it, or let the automatic run pay it."),
    "WAIT": _row("Not due yet, and paying early saves nothing."),
    "HOLD": _row("A check failed that a reviewer cannot accept.", "Open the invoice. It shows the next step."),
    "ESCALATE": _row("A person has to look at this first.", "Open the invoice. It shows the next step."),
}

#: Every policy check: what it confirms, and what to do when it fails. The console shows these next
#: to a failed check, so the plain line must read true whatever the result.
CHECKS: dict[str, dict[str, Any]] = {
    "invoice_payable": _row(
        "The bill must be open in the accounting system.",
        "Look at the bill in the accounting system. It may be a draft, paid, cancelled or not linked.",
    ),
    "accounting_invoice_match": _row(
        "Amount, currency, supplier and lines must match the bill in the accounting system.",
        "Correct the bill in the accounting system. A reviewer cannot accept a difference.",
    ),
    "erp_link_required": _row(
        "The invoice must be linked to a bill in the accounting system.",
        "Link it to its Purchase Invoice on this page, then run the checks again.",
    ),
    "duplicate_invoice": _row("The same bill must not be in the accounting system twice."),
    "supplier_record": _row("The supplier must exist in the accounting system.", "Add or correct the supplier there."),
    "supplier_blocked": _row(
        "The supplier is on hold or disabled in the accounting system.",
        "Find out why. If it is a mistake, remove the hold there.",
    ),
    "invoice_line_total": _row(
        "The lines must add up to the total.",
        "Correct the lines or the total in the accounting system, or have a reviewer accept the difference.",
    ),
    "purchase_order_match": _row(
        "The purchase order must cover what was billed.",
        "Correct the purchase order or the invoice lines, or have a reviewer accept the difference.",
    ),
    "missing_purchase_order": _row(
        "The invoice needs a purchase order.",
        "Link one in the accounting system, or have a reviewer accept the invoice without it.",
    ),
    "receipt_match": _row(
        "The billed quantities must have been received.",
        "Record the missing receipt in the accounting system, or have a reviewer accept the difference.",
    ),
    "missing_receipt": _row(
        "The invoice needs a goods receipt.",
        "Record it in the accounting system, or have a reviewer accept the invoice without it.",
    ),
    "settlement_currency": _row(
        "The invoice must be in USDC or in a currency with a set exchange rate.",
        "Set an exchange rate for this currency in the settings.",
    ),
    "payee_mismatch": _row(
        "The invoice shows a different wallet than the supplier record. Payments only go to the wallet in the supplier record.",
        "Ask the supplier which wallet is right. Then a reviewer can accept this.",
    ),
    "wallet_unverified": _row(
        "Someone must have verified the supplier wallet.",
        "Confirm the wallet with the supplier, then mark it as verified in the accounting system. A reviewer cannot skip this.",
    ),
    "address_screening": _row(
        "The supplier is checked against sanctions and risk lists.", "Look at the result, then have a reviewer decide."
    ),
    "screening_flagged": _row(
        "The supplier matches a sanctions or risk list.",
        "Do not pay. Compare the match with the original list. A reviewer can accept a false match only if your settings allow it.",
    ),
    "screening_ambiguous": _row(
        "The supplier may be on a sanctions or risk list. The screening could not tell.",
        "Look at the possible match, then have a reviewer decide.",
    ),
    "screening_unavailable": _row(
        "The screening gave no result.",
        "Check the connection to the screening provider and run the checks again, or have a reviewer decide.",
    ),
    "amount_limit": _row("Larger amounts need a reviewer.", "Have a reviewer accept the amount."),
    "supplier_week_limit": _row(
        "Only so much may go to one supplier in 7 days without a reviewer. A large bill split into small ones "
        "would otherwise go through.",
        "Look at the other payments to this supplier. Then a reviewer can accept this.",
    ),
    "day_limit": _row(
        "Only so much may go out in 24 hours without a reviewer.",
        "Look at what was paid since yesterday. Then a reviewer can accept this.",
    ),
    "cash_reserve": _row(
        "The payment must not use up the reserve.", "Wait for more money, or have a reviewer accept it."
    ),
    "treasury_fresh": _row("The balance must be up to date.", "Run the checks again to read the balance."),
    "payment_timing": _row(
        "The invoice must be due soon, or have a discount for paying early.", "Nothing is wrong. Wait until it is due."
    ),
    "early_discount": _row("Looks for a discount for paying early."),
    "duplicate_number_same_supplier": _row(
        "This supplier already has an invoice with this number.",
        "Open the other Purchase Invoice and cancel or correct the duplicate. A reviewer cannot accept this.",
    ),
    "supplier_record_changed": _row(
        "The supplier record was edited recently. Fraud often starts with a changed wallet.",
        "Call the supplier on a number you already know and confirm the change. Then a reviewer can accept this.",
    ),
    "supplier_wallet_changed": _row(
        "The supplier has a different wallet than at the last payment. Changed payment details are a common kind of fraud.",
        "Call the supplier on a number you already know and confirm the new wallet. Then a reviewer can accept this.",
    ),
    "amount_outlier": _row(
        "The amount is much higher than usual for this supplier.",
        "Compare the invoice with its purchase order. Then a reviewer can accept this.",
    ),
    "duplicate_number_other_supplier": _row(
        "Another supplier used the same invoice number. This does not stop the payment."
    ),
    "similar_amount_recent": _row(
        "This supplier recently sent an invoice with a similar amount. This does not stop the payment."
    ),
    "history_insufficient": _row(
        "There are too few past payments to compare the amount. This does not stop the payment."
    ),
}

#: Every screening status, with what it means for payment.
SCREENING: dict[str, dict[str, Any]] = {
    "CLEAR": _row("No match on a sanctions or risk list."),
    "INCONCLUSIVE": _row(
        "The result is unclear.",
        "Depending on your settings, up to a quarter of the automatic limit can be paid, or a reviewer decides.",
    ),
    "UNAVAILABLE": _row(
        "The screening did not run, so the result counts as unclear.",
        "Set up a screening provider, or have a reviewer decide.",
    ),
    "FLAGGED": _row(
        "The supplier matches a sanctions or risk list.", "Do not pay. Compare the match with the original list."
    ),
}

#: Every attention item the operator console can show.
ATTENTION: dict[str, dict[str, Any]] = {
    "invoice_escalated": _row("Invoices that need a person.", "Open the invoice. It shows the next step."),
    "invoice_held": _row("Invoices on hold.", "Open the invoice. It shows the next step."),
    "invoice_needs_reconciliation": _row(
        "The checks could not run, or it is not clear whether a payment was sent.",
        "Open the invoice. It shows the next step. Do not pay it another way.",
    ),
    "invoice_failed": _row("A payment failed.", "Read the error and fix the cause."),
    "settlements_unconfirmed": _row(
        "Payments without a confirmation.", "Wait, or open the invoice for the next step. Do not pay them another way."
    ),
    "payments_not_in_ledger": _row(
        "Paid, but not in the accounting system yet.",
        "Read the error, then book the payment again. This never pays twice.",
    ),
    "payments_to_book_by_hand": _row(
        "Paid, but the invoice now has another bill or amount than the payment. The app doesn't book these.",
        "Open the invoice. It says what was paid. Book that by hand, then enter the number of the entry there.",
    ),
    "audit_chain_broken": _row(
        "The history did not pass its check.",
        "Open History and run the check to see why. Do not pay anything until you know the cause.",
    ),
    "reserve_breached": _row(
        "The balance is below the reserve.", "Send money to the payment contract, or lower the reserve in the settings."
    ),
    "wrong_contract": _row(
        "The app is connected to a payment contract it cannot use.",
        "Follow the steps in docs/operations.md under Changing to another payment contract.",
    ),
    "treasury_unreadable": _row("The balance could not be read.", "Check the connection to the payment provider."),
    "wallet_gas_low": _row(
        "The paying wallet is almost out of money for gas.",
        "Send it a little USDC. It only needs enough for gas, the money for suppliers is in the payment contract.",
    ),
    "payments_stopped": _row(
        "All payments are stopped.", "Setup shows who stopped them. An approver can allow them again there."
    ),
    "backup_overdue": _row(
        "There is no recent backup.",
        "Check whether the backup job is running. Until it does, make one by hand under Automation.",
    ),
    "unknown_payments": _row(
        "The contract paid something that this app has no record of.",
        "Stop all payments under Setup, then press Compare now on the Payments page to see them. It is harmless if "
        "the contract was used with another database before.",
    ),
    "guard_paused": _row(
        "The payment contract is paused, so no payment can go through.",
        "If you do not know why, find out who did it. Whoever holds the contract's treasurer key can end it.",
    ),
    "screenings_due": _row(
        "Suppliers with open invoices need a new sanctions check.", "Screen them again under Cash and suppliers."
    ),
    "worker_failing": _row("The automatic runs do not finish.", "Open Automation, read the error, and fix the cause."),
    "worker_never_ran": _row(
        "The automatic run has never started.", "Start it, or keep running the checks and payments by hand."
    ),
}

#: Every payment outcome the audit report can carry.
OUTCOMES: dict[str, dict[str, Any]] = {
    "settled_and_recorded": _row("Paid and in the accounting system."),
    "settled_not_recorded": _row(
        "Paid, but not in the accounting system yet.",
        "Open the payment, read the error, and book it again. This never pays twice.",
    ),
    "in_flight": _row("Sent. Waiting for confirmation."),
    "unconfirmed": _row(
        "It is not clear whether the money was sent.",
        "Open the invoice. It shows the next step. Do not pay it another way.",
    ),
    "failed": _row("The payment did not go through.", "Fix the cause, then pay again."),
    "rejected": _row("The payment was not sent in time and expired.", "Decide whether to pay it again."),
    "not_attempted": _row("Not paid yet."),
}

#: Every settlement confirmation status the payment row can carry.
CONFIRMATIONS: dict[str, dict[str, Any]] = {
    "CONFIRMED": _row("The payment provider confirmed the payment."),
    "PENDING": _row("Waiting for the payment provider to confirm it."),
    "UNCERTAIN": _row(
        "It is not clear whether the money was sent.",
        "Open the invoice. It shows the next step. Do not pay it another way.",
    ),
    "UNAVAILABLE": _row("The payment provider did not answer.", "Try again later."),
    "FAILED": _row(
        "The payment failed. It is not tried again automatically.",
        "Wait until this attempt expires, then run the checks and pay again.",
    ),
    "HASH_MISSING": _row(
        "Paid, but the transaction hash is missing.", "Look up the transaction at the payment provider."
    ),
    "EXPIRED_NO_RETRY": _row(
        "The payment was not sent in time and expired.", "The next automatic run closes it. Then you can pay again."
    ),
    "SUBMITTING": _row("Being sent right now."),
    "NOT_SUBMITTED": _row("Cleared for payment, but not sent yet."),
}

#: Every step of a worker pass.
STEPS: dict[str, dict[str, Any]] = {
    "reconcile": _row("Asks again about payments without a confirmation."),
    "writeback": _row("Books finished payments and fees in the accounting system."),
    "intake": _row("Imports open bills and runs their checks."),
    "autopay": _row("Pays invoices that passed all checks."),
    "cases": _row("Checks invoices on hold again when something about them changed."),
    "rescreen": _row("Checks suppliers against sanctions and risk lists again."),
    "observe": _row("Reads the balance and the payment limits."),
    "compare": _row("Looks on the blockchain for payments that this app doesn't know."),
}

#: Why a settled payment is not in the books yet. An adapter can also report a code of its own, and
#: the console says it has no words for that rather than inventing any.
WRITEBACK: dict[str, dict[str, Any]] = {
    "NETWORK_FEE_UNAVAILABLE": _row(
        "The network fee is not known yet, so it could not be booked.",
        "The next automatic run tries again. If it stays like this and you pay with a local key, your node leaves the "
        "fee out: set LOCAL_PAYMENT_RPC_URL to another node.",
    ),
    "ACCOUNTING_MAPPING_INCOMPLETE": _row(
        "Some accounting settings are missing.", "Complete them in the settings, then book the payment again."
    ),
    "PAID_FOR_ANOTHER_BILL": _row(
        "The invoice was linked to another bill after this payment was made, so nothing was booked.",
        "Book it by hand in the accounting system, on the bill it was made for. The invoice page names it.",
    ),
    "PAID_ANOTHER_AMOUNT": _row(
        "The invoice says another amount than what was paid, so nothing was booked.",
        "Book it by hand in the accounting system, with the amount that was paid.",
    ),
}

#: How a worker pass itself ended. A pass outcome is not a payment outcome: "failed" here means
#: the loop stopped, not that money did not move, and the two must not be read as the same word.
PASSES: dict[str, dict[str, Any]] = {
    "ok": _row("Everything worked."),
    "degraded": _row("One step had a problem. The other steps ran.", "Read the notes for that step and fix the cause."),
    "failed": _row("The run stopped before it was done.", "Read the error, fix the cause, and run it again."),
}

#: Every alert a pass can raise.
ALERTS: dict[str, dict[str, Any]] = {
    "worker_failing": _row("Several automatic runs in a row had problems."),
    "audit_chain_broken": _row("The history did not pass its check. Look at this first."),
    "reserve_breached": _row("The balance is below the reserve."),
    "settlements_unconfirmed": _row("Payments without a confirmation."),
    "payments_not_in_ledger": _row("Paid, but not in the accounting system yet."),
    "exception_case": _row("An invoice is on hold.", "Open the invoice. It shows the next step."),
}

#: The frequently misunderstood consequences, in plain questions.
GUARD: dict[str, dict[str, Any]] = {
    "caps": _row("There is a limit per payment, per period, and per supplier in each period."),
    "immutable": _row("The limits cannot be changed. New limits need a new contract."),
    "refund": _row("A refund does not free up the limit again.", "Wait for the next period."),
    "permit": _row("It fixes the wallet, the amount and the expiry date. The contract refuses anything else."),
    "pauser": _row(
        "One key can stop payments in the contract. It can't start them again, send money or change limits."
    ),
    "treasurer": _row(
        "Another key starts them again. It can also take all the money out of the contract, without a limit.",
        "Keep it away from this server.",
    ),
}

#: Setup states, for the settings a deployment can be missing.
SETUP: dict[str, dict[str, Any]] = {
    "set": _row("Set."),
    "missing": _row("Not set."),
    "demo_default": _row("Still has the example value.", "Set your own value before you pay real invoices."),
    "not_needed": _row("Not needed with your current setup."),
    "off": _row("Not set, so this feature is off.", "Set it if you want to use it."),
}

#: Risk tiers, with why unclear is not the same as bad.
TIERS: dict[str, dict[str, Any]] = {
    "low": _row("No match. Can be paid automatically up to the full limit."),
    "medium": _row(
        "Unclear. Needs a reviewer, or can be paid automatically up to a quarter of the limit if your settings allow it."
    ),
    "high": _row(
        "Matches a sanctions or risk list. Nothing is paid, unless your settings let a reviewer accept a false match."
    ),
}

#: The domain terms, for an operator who has never used a stablecoin. Each line has to stand on its
#: own inside a tooltip, because the reader is mid-sentence on another screen when they meet it, and
#: the console shows nothing rather than guessing when a key here is absent.
CONCEPTS: dict[str, dict[str, Any]] = {
    "usdc": _row(
        "A digital dollar. One USDC is meant to be worth one US dollar. It is sent over a blockchain, not through a bank."
    ),
    "stablecoin": _row("A digital coin with a steady price. USDC is one, tied to the US dollar."),
    "wallet": _row("An address that holds USDC, similar to a bank account number."),
    "testnet": _row(
        "A blockchain for testing. The money on it is worth nothing. With simulated payments nothing is sent at all, not even on a testnet."
    ),
    "treasury": _row("The USDC in the payment contract. Suppliers are paid from it."),
    "reserve_floor": _row(
        "Money that always stays in the payment contract. A payment that would use it needs a reviewer."
    ),
    "guard": _row(
        "A small program on the blockchain that holds the money for your suppliers. It pays only what this app signed, and never more than its limits per payment, per period and per supplier."
    ),
    "policy_check": _row("A rule an invoice has to pass before it can be paid."),
    "escalation": _row("An invoice that a person has to decide on. It is not paid until then."),
    "screening": _row(
        "A check of the supplier against sanctions and risk lists. If it did not run, the result counts as unclear."
    ),
    "tier": _row(
        "The screening result. It decides how much can be paid without a reviewer: the full limit if clear, at most a quarter if unclear, nothing if there is a match."
    ),
    "network_fee": _row(
        "A small charge for sending the payment. It is booked separately, so the supplier gets the full amount."
    ),
    "approval_token": _row("A second key that only reviewers have. It is needed to accept a problem."),
    "ledger": _row("Your accounting system, for example ERPNext."),
    "audit_chain": _row(
        "A signed log of every step. If someone edits or removes an earlier entry, the check finds it."
    ),
}


#: Reasons an audit chain verification can fail.
AUDIT: dict[str, dict[str, Any]] = {
    "signature_is_not_from_the_configured_signer": _row(
        "The entry was not signed with your key.",
        "If you changed the key, add the old address to PERMIT_SIGNING_RETIRED_ADDRESSES. If not, someone changed the entry.",
    ),
    "recorded_signer_is_not_the_configured_signer": _row(
        "The entry was signed with a different key.",
        "If you changed the key, add the old address to PERMIT_SIGNING_RETIRED_ADDRESSES.",
    ),
    "signature_is_missing": _row(
        "The entry has no signature.",
        "Someone may have changed it. Example invoices added by arc-payables-seed in version 0.2.0 or earlier have no signature either.",
    ),
    "entry_is_not_in_the_chain": _row(
        "The entry has no hash.", "It was added or changed directly in the database. Check who can write to the file."
    ),
    "prev_hash_does_not_match_the_previous_entry": _row(
        "An entry before this one was removed or changed.", "Compare the database with your last backup."
    ),
    "entry_contents_do_not_match_its_hash": _row(
        "The entry was changed after it was written.", "Compare the database with your last backup."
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


#: Words that say a payment went through. With simulated payments they get SIMULATED_NOTE, and only then: after a real
#: payment it would read as if nothing was paid.
SAYS_PAID = {
    ("STATES", "CONFIRMED"),
    ("STATES", "ERP_RECORDED"),
    ("OUTCOMES", "settled_and_recorded"),
    ("CONFIRMATIONS", "CONFIRMED"),
}
SIMULATED_NOTE = "The payment was simulated, so no money moved."


def published(*, simulated: bool) -> dict[str, dict[str, dict[str, Any]]]:
    """Every published table, the way the console reads it."""
    tables: dict[str, dict[str, dict[str, Any]]] = {}
    for name in PUBLISHED:
        rows = tables[name.lower()] = {}
        for code, row in globals()[name].items():
            note = f" {SIMULATED_NOTE}" if simulated and (name, code) in SAYS_PAID else ""
            rows[code] = {"plain": row["plain"] + note, "action": row.get("action")}
    return tables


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
