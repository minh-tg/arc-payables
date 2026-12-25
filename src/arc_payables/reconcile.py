"""Reconcile what this deployment recorded against what the guard actually settled.

A payment record is the agent's belief. The guard's ``PaymentExecuted`` log is what happened.
This module compares the two and refuses to blur the difference:

* Every claim it makes about an *observed* event is safe, because it saw the event.
* It never claims "not settled" from an absence. Absence of evidence depends on the block range
  that was actually searched, and a payment submitted before that range would simply not appear.
  Those cases are reported as unresolved uncertainty for a human, never as a failed payment.

The distinction matters because the two mistakes are not symmetric. Treating a settled payment as
failed leads to paying a supplier twice; treating an unresolved one as settled hides a missing
payment. Both are reported explicitly rather than averaged into a single "ok".

Nothing here signs, sends or repairs anything. It is read-only, and deliberately so: a
reconciliation tool that could also fix things would be the wrong tool to point at an incident.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from eth_abi import decode as abi_decode
from eth_utils import to_checksum_address

from .domain import units_to_usdc
from .local_payment import PAYMENT_EXECUTED_TOPIC
from .settings import Settings, get_settings
from .verify_arc import RpcClient, provider_view

#: Severity. ``blocking`` means the books and the chain disagree and a person must act.
#: ``review`` means uncertainty a person must resolve; it is not proof of a fault.
BLOCKING = "blocking"
REVIEW = "review"

# Finding kinds. Stable strings: an operator's runbook and the console both key off these.
CHAIN_UNREACHABLE = "chain_unreachable"
WRONG_CHAIN = "wrong_chain"
NO_GUARD_CONFIGURED = "no_guard_configured"
PROVIDER_NOT_LIVE = "provider_not_live"
RANGE_TRUNCATED = "range_truncated"
MALFORMED_EVENT = "malformed_event"
DUPLICATE_SETTLEMENT_EVENTS = "duplicate_settlement_events"
SETTLED_NOT_RECORDED = "settled_not_recorded"
DUPLICATE_PAYMENT_ID_RECORDS = "duplicate_payment_id_records"
SHARED_TRANSACTION_HASH = "shared_transaction_hash"
RECORDED_TRANSACTION_LACKS_EVENT = "recorded_transaction_lacks_event"
SETTLEMENT_WITHOUT_EVIDENCE = "settlement_without_evidence"
SETTLED_BUT_RECORDED_FAILED = "settled_but_recorded_failed"
SETTLED_BUT_RECORDED_OPEN = "settled_but_recorded_open"
TRANSACTION_HASH_MISMATCH = "transaction_hash_mismatch"
UNRESOLVED_UNCERTAINTY = "unresolved_uncertainty"
NOT_SETTLED_PROVEN = "not_settled_proven"
PROVIDER_RESOLUTION_REQUIRED = "provider_resolution_required"
AMOUNT_MISMATCH = "amount_mismatch"
RECIPIENT_MISMATCH = "recipient_mismatch"
TOKEN_MISMATCH = "token_mismatch"
EVIDENCE_MISMATCH = "evidence_mismatch"
PAYER_MISMATCH = "payer_mismatch"
GUARD_MISMATCH = "guard_mismatch"
CHAIN_ID_MISMATCH = "chain_id_mismatch"

#: States in which the record asserts the money moved. A record that says this and has no
#: on-chain evidence is a blocking disagreement, not a pending item.
SETTLED_STATES = frozenset({"CONFIRMED", "ERP_PENDING", "ERP_RECORDED"})
SETTLED_CONFIRMATIONS = frozenset({"CONFIRMED"})
FAILED_STATES = frozenset({"FAILED"})
#: States where a submission was attempted but nothing was proven either way. These must be
#: resolved, because the money may have moved.
ATTEMPTED_UNCERTAIN_STATES = frozenset({"SUBMITTED", "NEEDS_RECONCILIATION"})
#: AUTHORIZED means an authorization exists and nothing was sent. That is an ordinary state, not
#: an unresolved one, so it is deliberately absent from the set above and is never reported.

#: Bound on how much chain history one run will scan. Exceeding it is reported, never hidden.
MAX_SCAN_BLOCKS = 200_000
LOG_CHUNK_BLOCKS = 10_000
#: The newest blocks are compared but not saved as read. A public node is several machines, and one that is a few
#: seconds behind would answer "nothing" for blocks it does not have yet.
UNSAVED_TAIL_BLOCKS = 100
#: How nodes say that they do not keep old state. A plain "internal error" or a limit on requests is not that.
NO_OLD_STATE = re.compile(r"trie|prun|state|archive|histor|not available", re.IGNORECASE)
#: Seconds between the tries of one log query. The public node sometimes answers "internal error" once.
LOG_RETRY_WAITS = (0.5, 1.0)
#: Seconds the command waits when the node refuses everything, before it gives up.
CATCH_UP_WAITS = (5, 15, 30, 60)
#: Seconds one comparison may spend waiting for a node that limits requests. A full search needed about 5.
RATE_LIMIT_PATIENCE = 30.0


@dataclass(frozen=True)
class Observation:
    """One ``PaymentExecuted`` log, as the chain reports it."""

    payment_id: str
    evidence_hash: str
    payer: str
    recipient: str
    token: str
    amount_units: int
    transaction_hash: str
    block_number: int
    log_index: int


@dataclass(frozen=True)
class Finding:
    kind: str
    severity: str
    detail: str
    invoice_id: str | None = None
    payment_id: str | None = None
    transaction_hash: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "detail": self.detail,
            "invoice_id": self.invoice_id,
            "payment_id": self.payment_id,
            "transaction_hash": self.transaction_hash,
        }


@dataclass
class Report:
    ok: bool
    coverage: dict[str, Any]
    findings: list[Finding] = field(default_factory=list)
    observations: int = 0
    records: int = 0

    @property
    def blocking(self) -> list[Finding]:
        return [finding for finding in self.findings if finding.severity == BLOCKING]

    @property
    def review(self) -> list[Finding]:
        return [finding for finding in self.findings if finding.severity == REVIEW]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "coverage": self.coverage,
            "observations": self.observations,
            "records": self.records,
            "blocking": len(self.blocking),
            "review": len(self.review),
            "findings": [finding.to_dict() for finding in self.findings],
        }


class ReconciliationUnavailable(RuntimeError):
    """The chain could not be read, so no comparison is possible."""


def _normalise_address(value: str | None) -> str:
    if not value:
        return ""
    try:
        return to_checksum_address(value).lower()
    except Exception:
        return str(value).lower()


def _decode_payment_log(log: dict[str, Any]) -> Observation | None:
    """Decode one log, or None when it is not a well-formed ``PaymentExecuted``.

    Returns None rather than raising so the caller can report the malformed entry: an
    undecodable event from the guard address is itself something worth telling an operator.
    """
    topics = log.get("topics") or []
    data = str(log.get("data") or "")
    if len(topics) != 4 or str(topics[0]).lower() != PAYMENT_EXECUTED_TOPIC.lower():
        return None
    try:
        raw = bytes.fromhex(data.removeprefix("0x"))
        if len(raw) != 96:
            return None
        recipient, token, amount = abi_decode(["address", "address", "uint256"], raw)
        return Observation(
            payment_id="0x" + str(topics[1]).removeprefix("0x"),
            evidence_hash="0x" + str(topics[2]).removeprefix("0x"),
            payer=_normalise_address("0x" + str(topics[3])[-40:]),
            recipient=_normalise_address(recipient),
            token=_normalise_address(token),
            amount_units=int(amount),
            transaction_hash=str(log.get("transactionHash") or ""),
            block_number=int(str(log.get("blockNumber") or "0x0"), 16),
            log_index=int(str(log.get("logIndex") or "0x0"), 16),
        )
    except Exception:
        return None


def _fetch_logs(rpc: Any, guard: str, from_block: int, to_block: int) -> list[dict[str, Any]]:
    """Fetch guard logs in chunks, so a wide range does not fail the whole run.

    A ``None`` result is treated as a failed query rather than an empty one: an RPC endpoint
    that answers with nothing is not evidence that nothing happened.
    """
    logs: list[dict[str, Any]] = []
    start = from_block
    while start <= to_block:
        end = min(start + LOG_CHUNK_BLOCKS - 1, to_block)
        batch = _patient_call(
            rpc,
            "eth_getLogs",
            [{"address": guard, "topics": [PAYMENT_EXECUTED_TOPIC], "fromBlock": hex(start), "toBlock": hex(end)}],
        )
        if batch is None:
            raise ReconciliationUnavailable(f"eth_getLogs returned nothing for blocks {start}-{end}")
        logs.extend(batch)
        start = end + 1
    return logs


def _patient_call(rpc: Any, method: str, params: list) -> Any:
    for wait in LOG_RETRY_WAITS:
        try:
            return rpc.call(method, params)
        except Exception:
            time.sleep(wait)
    return rpc.call(method, params)


def _creation_block(rpc: Any, guard: str, token: str, latest: int) -> int:
    """The block a contract was created in, found by asking for its code in about 27 blocks.

    A node that does not keep old state answers with an error. Then the search starts at block 0, which takes
    longer and proves the same. A refused or lost request says nothing about the node, so it is left to the next run.
    """

    def exists(block: int, address: str = guard) -> bool:
        return len(str(_patient_call(rpc, "eth_getCode", [address, hex(block)]) or "0x")) > 2

    if not exists(latest):
        raise ReconciliationUnavailable(f"there is no contract at {guard} on this network")
    first, last = 0, latest
    try:
        while first < last:
            middle = (first + last) // 2
            if exists(middle):
                last = middle
            else:
                first = middle + 1
        # A node can also answer "no code" for state it dropped. The token is older than the contract that pays
        # it, so a node that does not know the token there either has forgotten that time.
        if first > 0 and not exists(first - 1, token):
            return 0
    except RuntimeError as exc:
        if not NO_OLD_STATE.search(str(exc)):
            raise
        return 0
    return first


def read_history(
    store: Any, settings: Settings, *, rpc: Any | None = None, max_blocks: int | None = None
) -> dict[str, Any] | None:
    """Read the contract's payments on from where the last run stopped, and save them with the progress.

    Reads at most ``max_blocks`` (``MAX_SCAN_BLOCKS`` by default), and less when the node stops answering. Every
    answered query is saved at once. Fails only when nothing at all could be read. Returns None when payments do not go through a contract.
    """
    view = provider_view(settings)
    guard = view.guard_address
    if not view.live or not guard:
        return None
    rpc = rpc if rpc is not None else RpcClient(view.rpc_url, patience=RATE_LIMIT_PATIENCE)
    chain_id = int(rpc.call("eth_chainId", []), 16)
    if chain_id != settings.network.chain_id:
        raise ReconciliationUnavailable(f"the node is on chain {chain_id}, not on {settings.network.label}")
    latest = int(rpc.call("eth_blockNumber", []), 16)
    if store.contract_history(chain_id, guard) is None:
        store.start_contract_history(chain_id, guard, _creation_block(rpc, guard, settings.network.usdc, latest))
    first = store.contract_history(chain_id, guard)["through_block"] + 1
    settled = latest - UNSAVED_TAIL_BLOCKS
    stop = min(settled, first + (MAX_SCAN_BLOCKS if max_blocks is None else max_blocks) - 1)
    began = first
    while first <= stop:
        last = min(first + LOG_CHUNK_BLOCKS - 1, stop)
        try:
            logs = _fetch_logs(rpc, guard, first, last)
        except Exception:
            if first == began:
                raise
            break  # The public node limits how much one address may ask. The next run goes on from here.
        store.extend_contract_history(chain_id, guard, first, last, logs)
        first = last + 1
    history = store.contract_history(chain_id, guard)
    through = history["through_block"]
    at = None
    if through >= history["from_block"]:
        # Only for showing the date. Without an answer the earlier date stays, which claims less than was read.
        with contextlib.suppress(Exception):
            seconds = _patient_call(rpc, "eth_getBlockByNumber", [hex(through), False])["timestamp"]
            at = datetime.fromtimestamp(int(str(seconds), 16), UTC).isoformat()
    store.finish_contract_history(chain_id, guard, through, at, through >= settled)
    return store.contract_history(chain_id, guard)


def unknown_payments(store: Any, settings: Settings) -> list[dict[str, Any]]:
    """Payments of the configured contract that this app has no record of, from what was read so far."""
    return store.unknown_contract_payments(settings.network.chain_id, provider_view(settings).guard_address)


def _records(store: Any) -> list[dict[str, Any]]:
    """Every recorded payment, joined to the invoice state it belongs to."""
    rows: list[dict[str, Any]] = []
    for invoice, invoice_state in store.list_invoices():
        payment = store.get_payment(invoice.id)
        if payment is None:
            continue
        # Attempts a retry replaced are compared too. They are recorded as failed, so one that the
        # chain shows as settled is a double payment and must be named against its invoice.
        attempts = [(payment, payment.get("state") or invoice_state)]
        attempts += [(attempt, attempt.get("state") or "FAILED") for attempt in store.payment_attempts(invoice.id)]
        for record, state in attempts:
            rows.append(
                {
                    "invoice_id": invoice.id,
                    "invoice_number": invoice.invoice_number,
                    "permit": record.get("permit") or {},
                    "payment_id": record.get("payment_id"),
                    "state": state,
                    "confirmation_status": record.get("confirmation_status"),
                    "transaction_hash": record.get("transaction_hash"),
                    "provider_transaction_id": record.get("provider_transaction_id"),
                }
            )
    return rows


def _claimed_settled(record: dict[str, Any]) -> bool:
    return (
        str(record["state"]).upper() in SETTLED_STATES
        or str(record["confirmation_status"] or "").upper() in SETTLED_CONFIRMATIONS
    )


def _compare(record: dict[str, Any], observed: Observation) -> list[Finding]:
    """Compare a record against the event that settles it, field by field."""
    findings: list[Finding] = []
    permit = record["permit"]
    identity = {
        "invoice_id": record["invoice_id"],
        "payment_id": record["payment_id"],
        "transaction_hash": observed.transaction_hash,
    }

    def add(kind: str, detail: str) -> None:
        findings.append(Finding(kind, BLOCKING, detail, **identity))

    recorded_amount = permit.get("amount_units")
    if recorded_amount is None or int(recorded_amount) != observed.amount_units:
        add(
            AMOUNT_MISMATCH,
            f"the record authorizes {units_to_usdc(int(recorded_amount or 0))} USDC but the guard "
            f"settled {units_to_usdc(observed.amount_units)} USDC",
        )
    if _normalise_address(permit.get("recipient")) != observed.recipient:
        add(
            RECIPIENT_MISMATCH,
            f"the record pays {permit.get('recipient')} but the guard paid {observed.recipient}",
        )
    if _normalise_address(permit.get("token")) != observed.token:
        add(TOKEN_MISMATCH, f"the record uses token {permit.get('token')} but the guard used {observed.token}")
    recorded_evidence = str(permit.get("evidence_hash") or "").lower()
    if recorded_evidence != observed.evidence_hash.lower():
        add(
            EVIDENCE_MISMATCH,
            "the evidence hash the record authorized does not match the hash the guard settled; "
            "the decision that was paid is not the decision on file",
        )
    if _normalise_address(permit.get("payer")) != observed.payer:
        add(PAYER_MISMATCH, f"the record pays from {permit.get('payer')} but the guard paid from {observed.payer}")
    return findings


def _check_deployment(record: dict[str, Any], guard: str, chain_id: int) -> list[Finding]:
    """A record from another deployment must not be reconciled against this one."""
    permit = record["permit"]
    findings: list[Finding] = []
    identity = {"invoice_id": record["invoice_id"], "payment_id": record["payment_id"]}
    recorded_guard = permit.get("guard_address")
    if recorded_guard and _normalise_address(recorded_guard) != _normalise_address(guard):
        findings.append(
            Finding(
                GUARD_MISMATCH,
                BLOCKING,
                f"the record was authorized for guard {recorded_guard} but this deployment reconciles {guard}",
                **identity,
            )
        )
    recorded_chain = permit.get("chain_id")
    if recorded_chain is not None and int(recorded_chain) != chain_id:
        findings.append(
            Finding(
                CHAIN_ID_MISMATCH,
                BLOCKING,
                f"the record was authorized for chain {recorded_chain}, not {chain_id}",
                **identity,
            )
        )
    return findings


def reconcile(
    store: Any,
    settings: Settings,
    *,
    rpc: Any | None = None,
    from_block: int | None = None,
    to_block: int | None = None,
    lookback_blocks: int | None = None,
) -> Report:
    """Compare recorded authorizations with the guard's settlement log.

    Without a range this covers the contract's whole history: it continues ``read_history`` and compares
    everything saved so far plus the newest blocks. ``from_block``/``to_block`` bound the search and are reported verbatim, because every
    conclusion drawn from an absence depends on them.
    """
    view = provider_view(settings)
    guard = view.guard_address
    coverage: dict[str, Any] = {
        "provider": view.name,
        "guard_address": guard,
        "rpc_url": view.rpc_url,
        "from_block": from_block,
        "to_block": to_block,
        "complete_from_block": from_block,
        "chain_id": None,
        "compared_through": None,
    }
    whole_history = from_block is None and to_block is None and lookback_blocks is None
    if not view.live:
        # A mock deployment settles against its own database. Comparing those rows with a chain
        # would manufacture findings, so the honest answer is that there is nothing to reconcile.
        return Report(
            ok=True,
            coverage=coverage,
            findings=[
                Finding(
                    PROVIDER_NOT_LIVE,
                    REVIEW,
                    f"the {view.label} provider settles against the local database and moves no money, so "
                    "there is no on-chain settlement to reconcile; this report says nothing about a real chain",
                )
            ],
        )
    if not guard:
        return Report(
            ok=False,
            coverage=coverage,
            findings=[
                Finding(
                    NO_GUARD_CONFIGURED,
                    BLOCKING,
                    f"the {view.label} provider has no guard address configured, so there is nothing to "
                    "reconcile against; a settlement cannot be confirmed without the contract that made it",
                )
            ],
        )

    own_client = rpc is None
    rpc = rpc if rpc is not None else RpcClient(view.rpc_url, patience=RATE_LIMIT_PATIENCE)
    try:
        chain_id = int(rpc.call("eth_chainId", []), 16)
    except Exception as exc:
        coverage["error"] = f"{type(exc).__name__}"
        return Report(
            ok=False,
            coverage=coverage,
            findings=[
                Finding(
                    CHAIN_UNREACHABLE,
                    BLOCKING,
                    f"the chain could not be read ({type(exc).__name__}), so recorded payments were not "
                    "compared with anything; no conclusion about settlement can be drawn",
                )
            ],
        )
    coverage["chain_id"] = chain_id
    if chain_id != settings.network.chain_id:
        return Report(
            ok=False,
            coverage=coverage,
            findings=[
                Finding(
                    WRONG_CHAIN,
                    BLOCKING,
                    f"the RPC endpoint reports chain id {chain_id}, not {settings.network.label} "
                    f"({settings.network.chain_id}); refusing to reconcile against an endpoint that is not "
                    "the deployment's chain",
                )
            ],
        )

    findings: list[Finding] = []
    history: dict[str, Any] | None = None
    try:
        if whole_history:
            # With a client of its own, because reading can use up all the waiting one client may do.
            history = read_history(store, settings, rpc=None if own_client else rpc)
        latest = int(rpc.call("eth_blockNumber", []), 16)
        end = latest if to_block is None else int(to_block)
        if lookback_blocks is not None:
            start = max(0, end - int(lookback_blocks))
        elif from_block is not None:
            start = int(from_block)
        elif history is not None:
            # Blocks that are not saved yet. More than the cap when the history is still being read.
            start = history["through_block"] + 1
        else:
            start = 0
        # A range wider than the cap is scanned from the newest end, and the report says so.
        # Silently narrowing the range would turn "not seen" into "did not happen".
        if end - start + 1 > MAX_SCAN_BLOCKS:
            truncated = end - MAX_SCAN_BLOCKS + 1
            findings.append(
                Finding(
                    RANGE_TRUNCATED,
                    REVIEW,
                    f"the payments are compared up to block {start - 1} and from block {truncated} on. The blocks "
                    "between them follow with the next automatic runs, or when you run this again"
                    if history
                    else f"the requested range {start}-{end} exceeds the {MAX_SCAN_BLOCKS}-block scan cap; only "
                    f"{truncated}-{end} was searched, so an absent event in the older range proves nothing",
                )
            )
            start = truncated
        coverage["from_block"] = start
        coverage["to_block"] = end
        coverage["complete_from_block"] = start
        newest_read = True
        try:
            logs = _fetch_logs(rpc, guard, start, end)
        except Exception:
            if history is None or history["through_block"] < history["from_block"]:
                raise
            newest_read, logs = False, []
            coverage.update(to_block=history["through_block"], newest_read=False)
            findings = [  # Instead of a note about the gap before the newest blocks, which were not read now.
                Finding(
                    RANGE_TRUNCATED,
                    REVIEW,
                    f"the node did not answer for the blocks after {history['through_block']}, so only the payments "
                    "up to there were compared. Try again in a minute",
                )
            ]
        if history is not None:
            if newest_read and start == history["through_block"] + 1:
                # Nothing can have been paid before the contract existed, so this is the whole chain.
                coverage["from_block"] = coverage["complete_from_block"] = 0
            coverage["compared_through"] = history["through_time"]
            fresh = {(str(log.get("transactionHash")).lower(), log.get("logIndex")) for log in logs}
            logs += [
                log
                for log in store.contract_logs(chain_id, guard)
                if (str(log.get("transactionHash")).lower(), log.get("logIndex")) not in fresh
            ]
    except ReconciliationUnavailable:
        raise
    except Exception as exc:
        coverage["error"] = f"{type(exc).__name__}"
        return Report(
            ok=False,
            coverage=coverage,
            findings=findings
            + [
                Finding(
                    CHAIN_UNREACHABLE,
                    BLOCKING,
                    f"the guard's logs could not be read ({type(exc).__name__}); no conclusion about "
                    "settlement can be drawn from an empty or failed log query",
                )
            ],
        )

    observations: list[Observation] = []
    for log in logs:
        decoded = _decode_payment_log(log)
        if decoded is None:
            findings.append(
                Finding(
                    MALFORMED_EVENT,
                    BLOCKING,
                    "a log from the guard address is not a decodable PaymentExecuted event; the "
                    "settlement history cannot be fully accounted for",
                    transaction_hash=str(log.get("transactionHash") or "") or None,
                )
            )
            continue
        observations.append(decoded)

    records = _records(store)

    by_payment_id: dict[str, list[Observation]] = {}
    for observation in observations:
        by_payment_id.setdefault(observation.payment_id, []).append(observation)

    # Reverse direction: money the chain says moved. Safe regardless of the scan range,
    # because these are events that were actually seen.
    recorded_ids = {str(record["payment_id"]) for record in records if record.get("payment_id")}
    for payment_id, group in by_payment_id.items():
        if len(group) > 1:
            findings.append(
                Finding(
                    DUPLICATE_SETTLEMENT_EVENTS,
                    BLOCKING,
                    f"the guard settled {payment_id} {len(group)} times; the contract is supposed to make "
                    "this impossible, so either the log is not the guard's or something is very wrong",
                    payment_id=payment_id,
                    transaction_hash=group[0].transaction_hash,
                )
            )
        if payment_id not in recorded_ids:
            first = group[0]
            findings.append(
                Finding(
                    SETTLED_NOT_RECORDED,
                    BLOCKING,
                    f"the guard settled {units_to_usdc(first.amount_units)} USDC to {first.recipient} with no "
                    "payments row at all; money moved without a record of who authorized it",
                    payment_id=payment_id,
                    transaction_hash=first.transaction_hash,
                )
            )

    seen_ids: dict[str, str] = {}
    seen_hashes: dict[str, str] = {}
    for record in records:
        payment_id = str(record.get("payment_id") or "")
        if payment_id:
            if payment_id in seen_ids and seen_ids[payment_id] != record["invoice_id"]:
                findings.append(
                    Finding(
                        DUPLICATE_PAYMENT_ID_RECORDS,
                        BLOCKING,
                        f"payment {payment_id} is recorded against more than one invoice "
                        f"({seen_ids[payment_id]} and {record['invoice_id']}); one authorization cannot "
                        "belong to two obligations",
                        invoice_id=record["invoice_id"],
                        payment_id=payment_id,
                    )
                )
            seen_ids.setdefault(payment_id, record["invoice_id"])
        tx_hash = record.get("transaction_hash")
        if tx_hash:
            if tx_hash in seen_hashes and seen_hashes[tx_hash] != record["invoice_id"]:
                findings.append(
                    Finding(
                        SHARED_TRANSACTION_HASH,
                        BLOCKING,
                        f"transaction {tx_hash} is recorded against more than one payment "
                        f"({seen_hashes[tx_hash]} and {record['invoice_id']}); the chain settled it once",
                        invoice_id=record["invoice_id"],
                        transaction_hash=tx_hash,
                    )
                )
            seen_hashes.setdefault(tx_hash, record["invoice_id"])

    # Absence only proves something when the search provably covers the whole chain. Scanning
    # from a later block leaves an older settlement invisible, so the two conclusions must never
    # be merged into one.
    coverage_is_complete = coverage.get("complete_from_block") == 0 and end >= latest
    searched_until = 0
    with contextlib.suppress(Exception):
        searched_until = int(
            str(
                _patient_call(rpc, "eth_getBlockByNumber", [hex(max(0, end - UNSAVED_TAIL_BLOCKS)), False])["timestamp"]
            ),
            16,
        )

    earlier_payments: dict[str, dict[str, Observation]] = {}
    for record in records:
        payment_id = str(record.get("payment_id") or "")
        group = by_payment_id.get(payment_id, [])
        deployment = _check_deployment(record, guard, settings.network.chain_id)
        if not group and any(finding.kind == GUARD_MISMATCH for finding in deployment):
            # Authorized for the contract used before. That this contract knows nothing about it proves nothing.
            findings.extend(finding for finding in deployment if finding.kind != GUARD_MISMATCH)
            findings.extend(_check_earlier_contract(rpc, store, chain_id, record, earlier_payments))
            continue
        findings.extend(deployment)
        observed: Observation | None = group[0] if group else None

        if observed is None and record.get("transaction_hash"):
            # An exact transaction is better evidence than a window, and needs no range. When it
            # settles the question the record is finished: a second, weaker finding about the same
            # payment would only dilute the first.
            observed, concluded = _observation_from_receipt(rpc, record["transaction_hash"], findings, record, guard)
            if concluded and observed is None:
                continue

        if observed is not None:
            findings.extend(_compare_settled(record, observed))
            continue

        # Until its permit expires, a payment that is not on the chain can still get there. The chain's own clock
        # counts: a node that stopped yesterday shows nothing of today. So does the part every machine of a public
        # node has: the payment can be in the newest blocks and missing from this answer.
        expiry = int(record["permit"].get("expiry") or 0)
        absence_is_proof = coverage_is_complete and 0 < expiry < searched_until
        claimed = _claimed_settled(record)
        uncertain = str(record["state"]).upper() in ATTEMPTED_UNCERTAIN_STATES
        if not claimed and not uncertain:
            # An authorization that was never sent, or a payment already proven failed on chain,
            # has nothing to reconcile. Saying nothing is the correct output.
            continue

        if record.get("provider_transaction_id") and not (coverage_is_complete if claimed else absence_is_proof):
            findings.append(
                Finding(
                    PROVIDER_RESOLUTION_REQUIRED,
                    REVIEW,
                    "the payment was submitted through a custodial provider and was not seen in the "
                    "searched range, so only that provider can resolve its outcome; the chain alone cannot",
                    invoice_id=record["invoice_id"],
                    payment_id=payment_id,
                )
            )
            continue

        if not coverage_is_complete:
            findings.append(
                Finding(
                    UNRESOLVED_UNCERTAINTY,
                    REVIEW,
                    f"no settlement for {payment_id} was found in blocks {coverage['from_block']}-"
                    f"{coverage['to_block']}, but that is not the whole history, so this is not proof "
                    "that it did not settle. Re-run without a range to settle the question, or resolve "
                    "it from the recorded transaction, the guard's used() mapping, or the provider. "
                    "Never resend it on this evidence alone.",
                    invoice_id=record["invoice_id"],
                    payment_id=payment_id,
                )
            )
            continue

        if not claimed and not absence_is_proof:
            findings.append(
                Finding(
                    UNRESOLVED_UNCERTAINTY,
                    REVIEW,
                    f"no settlement for {payment_id} is on the chain yet, but it can still arrive until its "
                    "permit has expired. Do not pay it another way before that",
                    invoice_id=record["invoice_id"],
                    payment_id=payment_id,
                )
            )
            continue

        if claimed:
            findings.append(
                Finding(
                    SETTLEMENT_WITHOUT_EVIDENCE,
                    BLOCKING,
                    f"the record claims {record['state']}"
                    f"{'/' + str(record['confirmation_status']) if record.get('confirmation_status') else ''} "
                    f"but no settlement for {payment_id} exists anywhere on the chain; the ledger and the "
                    "chain disagree about whether money moved",
                    invoice_id=record["invoice_id"],
                    payment_id=payment_id,
                )
            )
            continue

        findings.append(
            Finding(
                NOT_SETTLED_PROVEN,
                REVIEW,
                f"no settlement for {payment_id} exists on the chain, and the search covered the whole "
                "chain, so this authorization did not settle. It can be re-evaluated rather than "
                "reconciled, and it must not be resent using the old authorization.",
                invoice_id=record["invoice_id"],
                payment_id=payment_id,
            )
        )

    ok = not any(finding.severity == BLOCKING for finding in findings)
    return Report(ok=ok, coverage=coverage, findings=findings, observations=len(observations), records=len(records))


def _compare_settled(record: dict[str, Any], observed: Observation) -> list[Finding]:
    """The record against its settlement, including a record that says the payment failed or is still open."""
    findings = _compare(record, observed)
    if str(record["state"]).upper() in FAILED_STATES:
        findings.append(
            Finding(
                SETTLED_BUT_RECORDED_FAILED,
                BLOCKING,
                f"the record says {record['state']} but the guard settled {observed.payment_id} in "
                f"{observed.transaction_hash}; the payment moved money that the books say did not happen",
                invoice_id=record["invoice_id"],
                payment_id=observed.payment_id,
                transaction_hash=observed.transaction_hash,
            )
        )
    elif not _claimed_settled(record):
        # Not blocking: right after sending, this is normal for a moment, and the worker finds it by itself.
        findings.append(
            Finding(
                SETTLED_BUT_RECORDED_OPEN,
                REVIEW,
                f"this payment went through in {observed.transaction_hash}, but the app still counts it as open "
                f"({record['state']}). The next automatic run corrects that. Do not pay it another way",
                invoice_id=record["invoice_id"],
                payment_id=observed.payment_id,
                transaction_hash=observed.transaction_hash,
            )
        )
    elif (
        record.get("transaction_hash") and str(record["transaction_hash"]).lower() != observed.transaction_hash.lower()
    ):
        findings.append(
            Finding(
                TRANSACTION_HASH_MISMATCH,
                BLOCKING,
                f"the app says this was paid in transaction {record['transaction_hash']}, but it was paid in "
                f"{observed.transaction_hash}. The booking in the accounting system may name the wrong one too",
                invoice_id=record["invoice_id"],
                payment_id=observed.payment_id,
                transaction_hash=observed.transaction_hash,
            )
        )
    return findings


def _check_earlier_contract(
    rpc: Any, store: Any, chain_id: int, record: dict[str, Any], known: dict[str, dict[str, Observation]]
) -> list[Finding]:
    """A payment authorized for the contract used before, checked against that contract.

    Its history as far as it was saved comes first, then the recorded transaction. That history is no longer
    continued, so a payment missing there is an open question and never proof that nothing was paid.
    """
    findings: list[Finding] = []
    contract = str(record["permit"]["guard_address"])
    payment_id = str(record.get("payment_id") or "")
    identity = {"invoice_id": record["invoice_id"], "payment_id": payment_id}
    if contract not in known:
        decoded = (_decode_payment_log(log) for log in store.contract_logs(chain_id, contract))
        known[contract] = {observation.payment_id: observation for observation in decoded if observation}
    observed = known[contract].get(payment_id)
    severity = BLOCKING
    if observed is None and record.get("transaction_hash"):
        observed, concluded = _observation_from_receipt(rpc, record["transaction_hash"], findings, record, contract)
        # A node that did not answer is no fault of the record.
        severity = BLOCKING if concluded else REVIEW
    if observed is not None:
        return [
            *_compare_settled(record, observed),
            Finding(
                GUARD_MISMATCH,
                REVIEW,
                f"paid by {contract}, the contract used before. The payment was found there",
                transaction_hash=observed.transaction_hash,
                **identity,
            ),
        ]
    if _claimed_settled(record) or str(record["state"]).upper() in ATTEMPTED_UNCERTAIN_STATES:
        findings.append(
            Finding(
                GUARD_MISMATCH,
                severity,
                f"the record was authorized for {contract}, the contract used before, and this comparison can't tell "
                "whether it was paid there. Open the payment and press Check or finish payment, which asks that "
                "contract. Do not pay it another way before that",
                **identity,
            )
        )
    return findings


def _observation_from_receipt(
    rpc: Any, transaction_hash: str, findings: list[Finding], record: dict[str, Any], guard: str
) -> tuple[Observation | None, bool]:
    """Look for the settlement inside a specific transaction the record names.

    A recorded transaction hash is exact evidence: it either contains the guard's event or it
    does not, with no dependence on a block range. A receipt that cannot be read is reported
    rather than treated as an empty transaction.

    Returns ``(observation, concluded)``. ``concluded`` is True when this settled the question
    either way, so the caller does not stack a weaker finding on top of a definitive one.
    """
    try:
        receipt = rpc.call("eth_getTransactionReceipt", [transaction_hash])
    except Exception as exc:
        findings.append(
            Finding(
                UNRESOLVED_UNCERTAINTY,
                REVIEW,
                f"the receipt for {transaction_hash} could not be read ({type(exc).__name__}), so this "
                "payment's outcome is unknown rather than absent",
                invoice_id=record["invoice_id"],
                payment_id=record.get("payment_id"),
                transaction_hash=transaction_hash,
            )
        )
        return None, False
    if not receipt:
        findings.append(
            Finding(
                RECORDED_TRANSACTION_LACKS_EVENT,
                BLOCKING,
                f"the record names transaction {transaction_hash} but the node has no receipt for it; the "
                "payment is recorded against a transaction that does not exist at this endpoint",
                invoice_id=record["invoice_id"],
                payment_id=record.get("payment_id"),
                transaction_hash=transaction_hash,
            )
        )
        return None, True
    for log in receipt.get("logs") or []:
        # The event must come from the guard being reconciled, not merely from whatever address the
        # transaction was sent to. Settlement can reach the guard through an intermediary, and
        # comparing against receipt["to"] would then skip a real settlement and report a blocking
        # mismatch about a transaction that did settle correctly.
        if _normalise_address(log.get("address")) != _normalise_address(guard):
            continue
        decoded = _decode_payment_log(log)
        if decoded is not None and decoded.payment_id == str(record.get("payment_id") or ""):
            return decoded, True
    findings.append(
        Finding(
            RECORDED_TRANSACTION_LACKS_EVENT,
            BLOCKING,
            f"the record names transaction {transaction_hash}, but that transaction contains no "
            "PaymentExecuted event for this payment; the recorded transaction is not the settlement",
            invoice_id=record["invoice_id"],
            payment_id=record.get("payment_id"),
            transaction_hash=transaction_hash,
        )
    )
    return None, True


def _format(report: Report) -> str:
    lines: list[str] = []
    coverage = report.coverage
    target = coverage.get("guard_address")
    lines.append(
        f"Settlement reconciliation ({coverage.get('provider')}"
        + (f" / {target}" if target else " / no guard configured")
        + ")"
    )
    if coverage.get("from_block") is not None:
        lines.append(
            f"  searched blocks {coverage['from_block']}-{coverage.get('to_block')} on chain {coverage.get('chain_id')}"
        )
    lines.append(f"  {report.records} recorded payment(s), {report.observations} settlement event(s) seen")
    if not report.findings:
        lines.append("  nothing to report: every recorded payment is accounted for")
        return "\n".join(lines)
    for label, group in (("BLOCKING", report.blocking), ("REVIEW", report.review)):
        for finding in group:
            target = finding.invoice_id or finding.payment_id or finding.transaction_hash or "-"
            lines.append(f"  {label:8} {finding.kind}: {finding.detail} [{target}]")
    return "\n".join(lines)


def _catch_up(store: Any, settings: Settings) -> None:
    """Read the rest of the contract's history. That can take an hour the first time, and seconds after that."""
    refusals = 0
    while True:
        try:
            history = read_history(store, settings)
        except Exception as exc:
            refusals += 1
            if refusals > len(CATCH_UP_WAITS) or isinstance(exc, ReconciliationUnavailable):
                # The report that follows says what is missing. What was read so far is saved.
                print(f"The history could not be read to the end ({type(exc).__name__}).", file=sys.stderr)
                return
            time.sleep(CATCH_UP_WAITS[refusals - 1])
            continue
        if history is None or history["caught_up"]:
            return
        refusals = 0
        until = history["through_time"] or f"block {history['through_block']}"
        print(f"Compared up to {until}, reading on", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare recorded payments with what the guard settled (read-only, signs nothing)"
    )
    parser.add_argument(
        "--from-block", type=int, default=None, help="First block to search (default: the whole history)"
    )
    parser.add_argument("--to-block", type=int, default=None, help="Last block to search (default: latest)")
    parser.add_argument("--lookback-blocks", type=int, default=None, help="Search this many blocks back instead")
    parser.add_argument("--json", action="store_true", help="Emit the report as JSON")
    args = parser.parse_args(argv)

    settings = get_settings()
    from .store import NetworkMismatch, SQLiteEvidenceStore

    # Only the database: the report needs no key and no provider, so it also runs when those are gone.
    store = SQLiteEvidenceStore(settings.database_path)
    store.initialize()
    try:
        store.check_network(settings.network.name, settings.network.chain_id, settings.network.label)
        if args.from_block is None and args.to_block is None and args.lookback_blocks is None:
            _catch_up(store, settings)
        report = reconcile(
            store,
            settings,
            from_block=args.from_block,
            to_block=args.to_block,
            lookback_blocks=args.lookback_blocks,
        )
    except (NetworkMismatch, ReconciliationUnavailable) as exc:
        print(f"FAIL  {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(_format(report))
    return 0 if report.ok else 1


if __name__ == "__main__":  # pragma: no cover - entry point
    raise SystemExit(main())
