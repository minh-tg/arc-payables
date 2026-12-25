"""Reconciliation: what the chain settled versus what this deployment recorded.

The tests are written around the two mistakes that cost real money and are not symmetric:
treating a settled payment as failed (pay twice) and treating an unresolved one as settled
(hide a missing payment). Several of them exist specifically to pin that boundary, because
the difference is a single comparison against zero and is easy to get subtly wrong.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from eth_abi import encode as abi_encode
from eth_utils import keccak
from mainnet_settings import MAINNET as _MAINNET

from arc_payables import reconcile as reconcile_module
from arc_payables.currency import USDCOnlyConverter
from arc_payables.domain import ARC_TESTNET_CHAIN_ID, ARC_TESTNET_USDC, USDC_SCALE
from arc_payables.local_payment import PAYMENT_EXECUTED_TOPIC
from arc_payables.mock_adapters import MockAccountingConnector, MockPaymentProvider
from arc_payables.policy import DeterministicPolicy
from arc_payables.reconcile import (
    CHAIN_UNREACHABLE,
    DUPLICATE_SETTLEMENT_EVENTS,
    GUARD_MISMATCH,
    MALFORMED_EVENT,
    NOT_SETTLED_PROVEN,
    PROVIDER_NOT_LIVE,
    RANGE_TRUNCATED,
    RECORDED_TRANSACTION_LACKS_EVENT,
    SETTLED_BUT_RECORDED_FAILED,
    SETTLED_BUT_RECORDED_OPEN,
    SETTLED_NOT_RECORDED,
    SETTLEMENT_WITHOUT_EVIDENCE,
    TRANSACTION_HASH_MISMATCH,
    UNRESOLVED_UNCERTAINTY,
    WRONG_CHAIN,
    ReconciliationUnavailable,
    reconcile,
)
from arc_payables.security import EIP712PermitSigner
from arc_payables.seed import seed_demo
from arc_payables.service import APWorkflow
from arc_payables.settings import Settings
from arc_payables.store import SQLiteEvidenceStore

POLICY_KEY = "0x" + "11" * 32
PAYER = "0x" + "aa" * 20
GUARD = "0x" + "bb" * 20
OTHER_GUARD = "0x" + "cc" * 20
RECIPIENT = "0x" + "dd" * 20


def _settings(tmp_path: Path, **overrides) -> Settings:
    """A live-provider deployment so reconciliation is meaningful, with no network use."""
    values = {
        "_env_file": None,
        "database_path": tmp_path / "reconcile.sqlite3",
        "payment_provider": "local",
        "local_payment_private_key": "0x" + "77" * 32,
        "local_payment_guard_address": GUARD,
        "local_payment_rpc_url": "https://rpc.invalid",
        "permit_signing_private_key": POLICY_KEY,
    }
    values.update(overrides)
    return Settings(**values)


def _workflow(tmp_path: Path, *, guard: str = GUARD, payer: str = PAYER):
    """A workflow whose recorded permits use the guard and payer under test."""
    settings = Settings(_env_file=None, database_path=tmp_path / "reconcile.sqlite3")
    store = SQLiteEvidenceStore(settings.database_path)
    store.initialize()
    legitimate_id, _ = seed_demo(store)
    signer = EIP712PermitSigner(POLICY_KEY)
    provider = MockPaymentProvider(store, signer=signer, wallet_address=payer, guard_address=guard)
    workflow = APWorkflow(
        store,
        MockAccountingConnector(store),
        provider,
        signer,
        DeterministicPolicy(settings, USDCOnlyConverter("USD")),
        settings,
    )
    return workflow, store, legitimate_id


def _settle(workflow, invoice_id: str) -> dict:
    workflow.evaluate(invoice_id)
    workflow.submit_payment(invoice_id)
    payment = workflow.store.get_payment(invoice_id)
    assert payment is not None
    assert payment["permit"], "the fixture must produce a real permit"
    return payment


def _expire_permit(store, invoice_id: str) -> None:
    """The permit ran out long before the newest block, so the payment cannot arrive any more."""
    payment = store.get_payment(invoice_id)
    permit = {**payment["permit"], "expiry": 1_700_000_000}
    store.update_payment(invoice_id, {"permit": permit}, payment["state"], "TEST_EXPIRE_PERMIT")


def _forget_transaction(store, invoice_id: str) -> None:
    """Model a process that died after submitting but before recording the hash.

    This is the case the block window exists for: there is no transaction to inspect, so the
    only evidence is a log search, and what that search can prove depends on where it started.
    """
    store.update_payment(
        invoice_id,
        {"transaction_hash": None, "provider_transaction_id": None, "confirmation_status": "PENDING"},
        "NEEDS_RECONCILIATION",
        "TEST_FORGET_TRANSACTION",
    )


def _log(
    payment: dict,
    *,
    amount_units: int | None = None,
    recipient: str | None = None,
    token: str | None = None,
    evidence_hash: str | None = None,
    payer: str | None = None,
    payment_id: str | None = None,
    tx_hash: str | None = None,
    block: int = 5,
    log_index: int = 0,
) -> dict:
    permit = payment["permit"]
    return {
        "address": GUARD,
        "topics": [
            PAYMENT_EXECUTED_TOPIC,
            payment_id or permit["payment_id"],
            evidence_hash or permit["evidence_hash"],
            "0x" + (payer or permit["payer"])[2:].rjust(64, "0"),
        ],
        "data": "0x"
        + abi_encode(
            ["address", "address", "uint256"],
            [
                recipient or permit["recipient"],
                token or ARC_TESTNET_USDC,
                amount_units if amount_units is not None else permit["amount_units"],
            ],
        ).hex(),
        "transactionHash": tx_hash or payment.get("transaction_hash") or "0x" + "99" * 32,
        "blockNumber": hex(block),
        "logIndex": hex(log_index),
    }


class StubRpc:
    """A scripted JSON-RPC endpoint. No network, no chain: every answer is deliberate."""

    def __init__(
        self,
        *,
        chain_id: int = ARC_TESTNET_CHAIN_ID,
        latest: int = 10,
        logs: list[dict] | None = None,
        receipts: dict[str, dict] | None = None,
        fail_on: set[str] | None = None,
        created: int = 0,
    ):
        self.created = created
        self.chain_id = chain_id
        self.latest = latest
        self.logs = logs or []
        self.receipts = receipts or {}
        self.fail_on = fail_on or set()
        self.calls: list[tuple[str, list]] = []

    def call(self, method: str, params: list):
        self.calls.append((method, params))
        if method in self.fail_on:
            raise RuntimeError(f"stub failure for {method}")
        if method == "eth_chainId":
            return hex(self.chain_id)
        if method == "eth_blockNumber":
            return hex(self.latest)
        if method == "eth_getLogs":
            query = params[0]
            start = int(str(query["fromBlock"]), 16)
            end = int(str(query["toBlock"]), 16)
            return [log for log in self.logs if start <= int(log["blockNumber"], 16) <= end]
        if method == "eth_getTransactionReceipt":
            return self.receipts.get(params[0])
        if method == "eth_getCode":
            created = self.created if params[0] == GUARD else 0  # USDC is as old as the chain.
            return "0x60" if int(params[1], 16) >= created else "0x"
        if method == "eth_getBlockByNumber":
            return {"timestamp": hex(1_790_000_000 + int(params[0], 16) // 2)}
        raise AssertionError(f"unexpected RPC call {method}")


def _kinds(report) -> set[str]:
    return {finding.kind for finding in report.findings}


# ---------------------------------------------------------------------------------------
# The clean case, and the direction that only ever uses events it actually saw
# ---------------------------------------------------------------------------------------


def test_a_settled_payment_reconciles_with_nothing_to_report(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[_log(payment)]))
    assert report.ok is True
    assert report.findings == []
    assert report.observations == 1
    assert report.records == 1


def test_settlement_with_no_record_at_all_is_blocking(tmp_path):
    """Money moved on chain that this deployment has no row for: the worst silent case."""
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)

    # The chain settles a payment the database has never heard of.
    stranger = _log(payment, payment_id="0x" + "ee" * 32)
    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[_log(payment), stranger]))
    assert report.ok is False
    assert SETTLED_NOT_RECORDED in _kinds(report)
    assert any("without a record" in finding.detail for finding in report.blocking)


def test_two_settlements_for_one_payment_id_are_blocking(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)

    report = reconcile(
        store,
        _settings(tmp_path),
        rpc=StubRpc(logs=[_log(payment, log_index=0), _log(payment, log_index=1, tx_hash="0x" + "98" * 32)]),
    )
    assert report.ok is False
    assert DUPLICATE_SETTLEMENT_EVENTS in _kinds(report)


def test_every_material_field_is_compared(tmp_path):
    """Each field is checked independently, so one mismatch cannot hide behind another."""
    for overrides, expected in (
        ({"amount_units": 1}, "amount_mismatch"),
        ({"recipient": "0x" + "12" * 20}, "recipient_mismatch"),
        ({"token": "0x" + "34" * 20}, "token_mismatch"),
        ({"evidence_hash": "0x" + "56" * 32}, "evidence_mismatch"),
        ({"payer": "0x" + "78" * 20}, "payer_mismatch"),
    ):
        workflow, store, invoice_id = _workflow(tmp_path / expected)
        payment = _settle(workflow, invoice_id)
        report = reconcile(store, _settings(tmp_path / expected), rpc=StubRpc(logs=[_log(payment, **overrides)]))
        assert report.ok is False, expected
        assert expected in _kinds(report), f"{expected} not reported: {_kinds(report)}"


def test_an_event_decoded_from_a_wrong_shape_log_is_reported_not_ignored(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)

    truncated = dict(_log(payment))
    truncated["data"] = "0x" + "00" * 64  # 64 bytes is not the 96-byte payload
    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[truncated]))
    assert report.ok is False
    assert MALFORMED_EVENT in _kinds(report)
    # A settlement that could not be decoded must not also be read as a missing one.
    assert report.observations == 0


# ---------------------------------------------------------------------------------------
# Absence: the boundary that decides between "unresolved" and "did not happen"
# ---------------------------------------------------------------------------------------


def test_absence_with_a_partial_window_is_unresolved_not_proven(tmp_path):
    """Scanning from a later block cannot prove an older settlement did not happen."""
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)
    _forget_transaction(store, invoice_id)

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(latest=10_000), from_block=9_000)
    assert UNRESOLVED_UNCERTAINTY in _kinds(report)
    assert SETTLEMENT_WITHOUT_EVIDENCE not in _kinds(report)
    assert NOT_SETTLED_PROVEN not in _kinds(report)
    # This is uncertainty, not a proven fault, so it must not be reported as blocking.
    assert report.ok is True
    assert any("not proof" in finding.detail for finding in report.review)


def test_absence_with_full_coverage_is_blocking_when_the_record_claims_settlement(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)
    # Keeps a settled state, but loses the transaction reference.
    store.update_payment(
        invoice_id,
        {"transaction_hash": None, "provider_transaction_id": None},
        "ERP_RECORDED",
        "TEST_FORGET_TRANSACTION",
    )

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[], latest=500), from_block=0)
    assert SETTLEMENT_WITHOUT_EVIDENCE in _kinds(report)
    assert report.ok is False


def test_full_coverage_without_settlement_proves_an_unsent_authorization_did_not_settle(tmp_path):
    """The one case where "did not settle" is a conclusion rather than a guess."""
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    # Rewind the record to a state that admits uncertainty, as a crash before broadcast would.
    _forget_transaction(store, invoice_id)
    _expire_permit(store, invoice_id)

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[], latest=500), from_block=0)
    assert NOT_SETTLED_PROVEN in _kinds(report)
    assert SETTLEMENT_WITHOUT_EVIDENCE not in _kinds(report)
    assert report.ok is True
    assert payment["permit"]["payment_id"]


def test_a_failed_record_that_settled_on_chain_is_blocking(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    store.update_payment(invoice_id, {"confirmation_status": "FAILED"}, "FAILED", "TEST_MARK_FAILED")

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[_log(payment)]))
    assert report.ok is False
    assert SETTLED_BUT_RECORDED_FAILED in _kinds(report)


@pytest.mark.parametrize(
    ("state", "confirmation"),
    [("AUTHORIZED", "NOT_SUBMITTED"), ("SUBMITTED", "PENDING"), ("NEEDS_RECONCILIATION", "UNCERTAIN")],
)
def test_a_settled_payment_the_app_still_calls_open_is_reported(tmp_path, state, confirmation):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    unknown = {"confirmation_status": confirmation, "transaction_hash": None, "provider_transaction_id": None}
    store.update_payment(invoice_id, unknown, state, "TEST_STILL_OPEN")

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[_log(payment)]))

    assert [(f.kind, f.severity, f.invoice_id) for f in report.findings] == [
        (SETTLED_BUT_RECORDED_OPEN, "review", invoice_id)
    ]
    assert payment["transaction_hash"] in report.findings[0].detail
    assert "every recorded payment is accounted for" not in reconcile_module._format(report)


def test_a_record_that_names_another_transaction_is_blocking(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    store.update_payment(invoice_id, {"transaction_hash": "0x" + "12" * 32}, payment["state"], "TEST_OTHER_HASH")

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[_log(payment)]))

    assert report.ok is False
    assert [(f.kind, f.invoice_id) for f in report.findings] == [(TRANSACTION_HASH_MISMATCH, invoice_id)]


def test_the_spelling_of_a_transaction_hash_is_no_difference(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    shouted = "0x" + payment["transaction_hash"][2:].upper()

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[_log(payment, tx_hash=shouted)]))

    assert report.findings == []


def test_an_unsent_authorization_is_not_reported_at_all(tmp_path):
    """Authorized-but-never-sent is a normal state, not a reconciliation finding."""
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)
    store.update_payment(
        invoice_id,
        {"confirmation_status": "NOT_SUBMITTED", "transaction_hash": None, "provider_transaction_id": None},
        "AUTHORIZED",
        "TEST_REWIND",
    )

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[], latest=500), from_block=0)
    assert report.findings == []
    assert report.ok is True


# ---------------------------------------------------------------------------------------
# Exact evidence: a named transaction needs no block range
# ---------------------------------------------------------------------------------------


def test_a_named_transaction_is_checked_directly_without_a_window(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    tx_hash = payment["transaction_hash"]
    assert tx_hash

    # No logs in any range, but the recorded transaction itself carries the event.
    receipt = {"to": GUARD, "logs": [_log(payment, tx_hash=tx_hash)]}
    report = reconcile(
        store, _settings(tmp_path), rpc=StubRpc(logs=[], latest=10_000, receipts={tx_hash: receipt}), from_block=9_000
    )
    assert report.ok is True
    assert report.findings == []


def test_a_named_transaction_without_the_event_is_blocking(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    tx_hash = payment["transaction_hash"]

    receipt = {"to": GUARD, "logs": []}
    report = reconcile(
        store, _settings(tmp_path), rpc=StubRpc(logs=[], latest=10_000, receipts={tx_hash: receipt}), from_block=9_000
    )
    assert report.ok is False
    assert RECORDED_TRANSACTION_LACKS_EVENT in _kinds(report)


def test_an_event_from_another_contract_in_the_same_transaction_is_not_the_settlement(tmp_path):
    """Only the guard's own event counts, even inside the recorded transaction."""
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    tx_hash = payment["transaction_hash"]

    foreign = dict(_log(payment, tx_hash=tx_hash))
    foreign["address"] = OTHER_GUARD
    report = reconcile(
        store,
        _settings(tmp_path),
        rpc=StubRpc(logs=[], latest=10_000, receipts={tx_hash: {"to": GUARD, "logs": [foreign]}}),
        from_block=9_000,
    )
    assert report.ok is False
    assert RECORDED_TRANSACTION_LACKS_EVENT in _kinds(report)


def test_a_settlement_reached_through_an_intermediary_is_still_recognised(tmp_path):
    """Settlement can reach the guard via another contract, so the log is matched to the guard.

    Filtering on the transaction's recipient address instead would skip the guard's own event here
    and report a blocking "the recorded transaction is not the settlement" for a transaction that
    settled correctly - a false alarm in the tool an operator reads during an incident.
    """
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    tx_hash = payment["transaction_hash"]

    forwarding = "0x" + "ab" * 20
    receipt = {"to": forwarding, "logs": [_log(payment, tx_hash=tx_hash)]}
    report = reconcile(
        store,
        _settings(tmp_path),
        rpc=StubRpc(logs=[], latest=10_000, receipts={tx_hash: receipt}),
        from_block=9_000,
    )
    assert report.findings == [], [finding.to_dict() for finding in report.findings]
    assert report.ok is True


def test_a_foreign_event_is_not_the_settlement_however_the_transaction_was_addressed(tmp_path):
    """A foreign event must not be accepted just because the transaction was addressed elsewhere."""
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    tx_hash = payment["transaction_hash"]

    foreign = dict(_log(payment, tx_hash=tx_hash))
    foreign["address"] = OTHER_GUARD
    receipt = {"to": "0x" + "ab" * 20, "logs": [foreign]}
    report = reconcile(
        store,
        _settings(tmp_path),
        rpc=StubRpc(logs=[], latest=10_000, receipts={tx_hash: receipt}),
        from_block=9_000,
    )
    assert report.ok is False
    assert RECORDED_TRANSACTION_LACKS_EVENT in _kinds(report)


def test_a_named_transaction_the_node_does_not_know_is_blocking(tmp_path):
    """The record names a transaction that does not exist: an exact, not a windowed, disagreement."""
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[], latest=10_000), from_block=9_000)
    assert report.ok is False
    assert _kinds(report) == {RECORDED_TRANSACTION_LACKS_EVENT}
    assert any("no receipt" in finding.detail for finding in report.blocking)


def test_an_unreadable_receipt_is_uncertainty_not_absence(tmp_path):
    """A receipt the node refuses to return is not a transaction without a settlement."""
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)

    report = reconcile(
        store,
        _settings(tmp_path),
        rpc=StubRpc(logs=[], latest=10_000, fail_on={"eth_getTransactionReceipt"}),
        from_block=9_000,
    )
    assert UNRESOLVED_UNCERTAINTY in _kinds(report)
    assert RECORDED_TRANSACTION_LACKS_EVENT not in _kinds(report)
    assert SETTLEMENT_WITHOUT_EVIDENCE not in _kinds(report)
    assert report.ok is True


# ---------------------------------------------------------------------------------------
# Fail-closed behaviour: never reconcile against the wrong thing
# ---------------------------------------------------------------------------------------


def test_an_unreachable_chain_produces_no_settlement_conclusion(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(fail_on={"eth_chainId"}))
    assert report.ok is False
    assert _kinds(report) == {CHAIN_UNREACHABLE}
    assert "no conclusion" in report.blocking[0].detail


def test_failed_log_query_is_not_read_as_an_empty_chain(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(fail_on={"eth_getLogs"}, latest=500))
    assert report.ok is False
    assert CHAIN_UNREACHABLE in _kinds(report)
    assert SETTLEMENT_WITHOUT_EVIDENCE not in _kinds(report)


def test_a_node_that_answers_a_log_query_with_nothing_ends_the_report(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)
    rpc = StubRpc()
    answer = rpc.call
    rpc.call = lambda method, params: None if method == "eth_getLogs" else answer(method, params)

    with pytest.raises(ReconciliationUnavailable, match="returned nothing for blocks 0-10"):
        reconcile(store, _settings(tmp_path), rpc=rpc)


def test_a_wrong_chain_is_refused_outright(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(chain_id=1))
    assert report.ok is False
    assert _kinds(report) == {WRONG_CHAIN}


def test_a_record_from_another_guard_is_not_reconciled_against_this_one(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path, guard=OTHER_GUARD)
    _settle(workflow, invoice_id)

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[]))
    assert report.ok is False
    assert GUARD_MISMATCH in _kinds(report)


def _from_the_contract_before(payment: dict, **changed) -> dict:
    return {**_log(payment, tx_hash=payment["transaction_hash"] or "0x" + "99" * 32, **changed), "address": OTHER_GUARD}


@pytest.mark.parametrize("known_from", ["saved history", "transaction"])
def test_a_payment_of_the_contract_used_before_is_checked_against_that_contract(tmp_path, monkeypatch, known_from):
    workflow, store, invoice_id = _workflow(tmp_path, guard=OTHER_GUARD)
    payment = _settle(workflow, invoice_id)

    def compared(log):
        if known_from == "transaction":
            return reconcile(
                store, _settings(tmp_path), rpc=StubRpc(receipts={payment["transaction_hash"]: {"logs": [log]}})
            )
        read = type(store).contract_logs
        monkeypatch.setattr(
            store, "contract_logs", lambda chain, at: [log] if at == OTHER_GUARD else read(store, chain, at)
        )
        return reconcile(store, _settings(tmp_path), rpc=StubRpc())

    report = compared(_from_the_contract_before(payment))
    assert report.ok is True, "changing the contract as planned is not a fault"
    assert [(f.kind, f.severity) for f in report.findings] == [(GUARD_MISMATCH, "review")]
    wrong = compared(_from_the_contract_before(payment, amount_units=payment["permit"]["amount_units"] + 1))
    assert wrong.ok is False and "amount_mismatch" in _kinds(wrong)


def test_an_unclear_payment_of_the_contract_used_before_is_never_called_unpaid(tmp_path):
    """The new contract knows nothing about it. "It did not settle" would let the bill be paid a second time."""
    workflow, store, invoice_id = _workflow(tmp_path, guard=OTHER_GUARD)
    _settle(workflow, invoice_id)
    _forget_transaction(store, invoice_id)
    _expire_permit(store, invoice_id)
    report = reconcile(store, _settings(tmp_path), rpc=StubRpc())
    assert NOT_SETTLED_PROVEN not in _kinds(report)
    assert [(f.kind, f.severity) for f in report.findings] == [(GUARD_MISMATCH, "blocking")]
    assert "Do not pay it another way" in report.findings[0].detail


def test_a_node_that_does_not_answer_is_no_fault_of_an_older_payment(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path, guard=OTHER_GUARD)
    _settle(workflow, invoice_id)
    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(fail_on={"eth_getTransactionReceipt"}))
    assert report.ok is True
    assert _kinds(report) == {UNRESOLVED_UNCERTAINTY, GUARD_MISMATCH}


def test_a_payment_the_contract_used_before_made_but_the_record_calls_failed_is_found(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path, guard=OTHER_GUARD)
    payment = _settle(workflow, invoice_id)
    store.update_payment(invoice_id, {"confirmation_status": "FAILED"}, "FAILED", "TEST_FAILED")
    rpc = StubRpc(receipts={payment["transaction_hash"]: {"logs": [_from_the_contract_before(payment)]}})
    report = reconcile(store, _settings(tmp_path), rpc=rpc)
    assert report.ok is False and SETTLED_BUT_RECORDED_FAILED in _kinds(report)


def test_a_mock_deployment_says_there_is_nothing_to_reconcile(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)

    report = reconcile(store, Settings(_env_file=None, database_path=tmp_path / "reconcile.sqlite3"), rpc=StubRpc())
    assert report.ok is True
    assert _kinds(report) == {PROVIDER_NOT_LIVE}
    # Nothing was queried: a mock deployment must not read a chain at all.
    assert not any(method == "eth_getLogs" for method, _ in StubRpc().calls)
    assert "no on-chain settlement" in report.review[0].detail


# ---------------------------------------------------------------------------------------
# Ranges and chunking
# ---------------------------------------------------------------------------------------


def test_a_range_wider_than_the_cap_is_scanned_from_the_newest_end_and_reported(tmp_path, monkeypatch):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    monkeypatch.setattr(reconcile_module, "MAX_SCAN_BLOCKS", 100)

    report = reconcile(
        store, _settings(tmp_path), rpc=StubRpc(logs=[_log(payment, block=9_999)], latest=10_000), from_block=0
    )
    assert RANGE_TRUNCATED in _kinds(report)
    assert report.coverage["from_block"] == 10_000 - 100 + 1
    assert report.ok is True  # truncation is a caveat about coverage, not a funds fault


def test_a_range_of_exactly_the_cap_is_searched_completely(tmp_path, monkeypatch):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    monkeypatch.setattr(reconcile_module, "MAX_SCAN_BLOCKS", 100)

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[_log(payment, block=0)], latest=99), from_block=0)
    assert RANGE_TRUNCATED not in _kinds(report)
    assert (report.coverage["from_block"], report.observations) == (0, 1)


def test_a_range_of_one_block_is_searched(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)

    rpc = StubRpc(logs=[_log(payment, block=5)])
    assert reconcile(store, _settings(tmp_path), rpc=rpc, from_block=5, to_block=5).observations == 1


def test_logs_are_chunked_without_losing_an_event_on_a_chunk_boundary(tmp_path, monkeypatch):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    monkeypatch.setattr(reconcile_module, "LOG_CHUNK_BLOCKS", 10)

    at_boundary = _log(payment, block=10)  # last block of the first chunk
    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[at_boundary], latest=25), from_block=0)
    assert report.observations == 1
    assert report.ok is True


def test_chunking_actually_issues_multiple_queries(tmp_path, monkeypatch):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    monkeypatch.setattr(reconcile_module, "LOG_CHUNK_BLOCKS", 10)
    rpc = StubRpc(logs=[_log(payment, block=25)], latest=25)

    report = reconcile(store, _settings(tmp_path), rpc=rpc, from_block=0)
    queried = [params[0] for method, params in rpc.calls if method == "eth_getLogs"]
    assert len(queried) == 3, queried
    assert [int(str(call["fromBlock"]), 16) for call in queried] == [0, 10, 20]
    assert report.observations == 1
    assert report.ok is True


def test_the_default_search_starts_at_genesis_so_absence_is_provable(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)
    store.update_payment(
        invoice_id,
        {"transaction_hash": None, "provider_transaction_id": None},
        "ERP_RECORDED",
        "TEST_FORGET_TRANSACTION",
    )

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[], latest=50))
    assert report.coverage["from_block"] == 0
    assert SETTLEMENT_WITHOUT_EVIDENCE in _kinds(report)


# ---------------------------------------------------------------------------------------
# End to end, against the real guard bytecode
# ---------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def chain():
    from arc_payables.fake_circle import DEFAULT_POLICY_KEY, AnvilChain

    with AnvilChain() as running:
        running.deploy_suite(EIP712PermitSigner(DEFAULT_POLICY_KEY).address)
        running.fund_native(running.wallet.address, 10**18)
        running.fund_payments(5_000 * USDC_SCALE)
        yield running


class _ChainRpc:
    """Adapt the in-process fake chain to the same call interface as RpcClient."""

    def __init__(self, chain):
        self.chain = chain

    def call(self, method: str, params: list):
        return self.chain.rpc(method, params)


def test_a_real_guard_settlement_reconciles_end_to_end(tmp_path, chain):
    """The decoder is checked against the deployed contract, not against a hand-built log."""
    from arc_payables.fake_circle import DEFAULT_POLICY_KEY
    from arc_payables.local_payment import LocalKeyPaymentProvider
    from arc_payables.seed import APPROVED_WALLET

    settings = Settings(
        _env_file=None,
        database_path=tmp_path / "e2e.sqlite3",
        payment_provider="local",
        accounting_provider="mock",
        local_payment_private_key=chain.wallet.key.hex(),
        local_payment_guard_address=chain.guard_address,
        local_payment_rpc_url=chain.url,
        local_payment_receipt_timeout_seconds=30,
        permit_signing_private_key=DEFAULT_POLICY_KEY,
    )
    store = SQLiteEvidenceStore(settings.database_path)
    store.initialize()
    invoice_id, _ = seed_demo(store)
    provider = LocalKeyPaymentProvider(settings, EIP712PermitSigner(DEFAULT_POLICY_KEY))
    workflow = APWorkflow(
        store,
        MockAccountingConnector(store),
        provider,
        provider.signer,
        DeterministicPolicy(settings, USDCOnlyConverter("USD")),
        settings,
    )
    try:
        workflow.evaluate(invoice_id)
        result = workflow.submit_payment(invoice_id)
        assert result["state"] == "ERP_RECORDED"
    finally:
        provider.close()

    report = reconcile(store, settings, rpc=_ChainRpc(chain), from_block=0)
    assert report.ok is True, [finding.to_dict() for finding in report.findings]
    assert report.observations == 1
    assert report.findings == []

    # And the amount really did move to the supplier the guard recorded.
    assert chain.erc20_balance(APPROVED_WALLET) == 250 * USDC_SCALE


def test_the_cli_report_does_not_claim_a_block_range_that_was_never_searched(tmp_path):
    """Output an operator reads must not imply a search that did not happen."""
    from arc_payables.reconcile import _format

    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)
    report = reconcile(store, Settings(_env_file=None, database_path=tmp_path / "reconcile.sqlite3"), rpc=StubRpc())
    rendered = _format(report)
    assert "mock" in rendered
    assert "no guard configured" in rendered
    assert "searched blocks" not in rendered
    assert "None" not in rendered


@pytest.mark.parametrize("provider", ["circle", "local"])
def test_the_cli_compares_a_signed_history_without_any_key(tmp_path, monkeypatch, capsys, provider):
    """It signs nothing, and it is needed most when a key was lost or withdrawn."""
    workflow, store, invoice_id = _workflow(tmp_path)
    store.set_audit_signer(workflow.signer)
    payment = _settle(workflow, invoice_id)
    settings = _settings(
        tmp_path,
        payment_provider=provider,
        circle_guard_address=GUARD,
        local_payment_private_key=None,
        permit_signing_private_key=None,
    )
    monkeypatch.setattr(reconcile_module, "get_settings", lambda: settings)
    monkeypatch.setattr(reconcile_module, "RpcClient", lambda _url, **_: StubRpc(logs=[_log(payment)]))
    entries = len(store.events(invoice_id))

    assert reconcile_module.main([]) == 0
    assert "every recorded payment is accounted for" in capsys.readouterr().out
    assert len(store.events(invoice_id)) == entries


def test_the_cli_refuses_a_database_of_another_network(tmp_path, monkeypatch, capsys):
    _, store, _ = _workflow(tmp_path)
    settings = _settings(tmp_path, **_MAINNET)
    monkeypatch.setattr(reconcile_module, "get_settings", lambda: settings)
    assert reconcile_module.main([]) == 2, "1 would mean that the books and the chain disagree"
    assert "belongs to Arc Testnet" in capsys.readouterr().err


def test_the_cli_report_names_the_range_and_the_severity(tmp_path):
    from arc_payables.reconcile import _format

    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)
    store.update_payment(
        invoice_id,
        {"transaction_hash": None, "provider_transaction_id": None},
        "ERP_RECORDED",
        "TEST_FORGET_TRANSACTION",
    )
    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[], latest=40), from_block=0)
    rendered = _format(report)
    assert "searched blocks 0-40 on chain 5042002" in rendered
    assert "BLOCKING" in rendered
    assert "settlement_without_evidence" in rendered


def test_the_topic_constant_matches_the_contract_event_signature():
    """One definition of the event shape, checked against the ABI signature itself."""
    signature = "PaymentExecuted(bytes32,bytes32,address,address,address,uint256)"
    assert PAYMENT_EXECUTED_TOPIC == "0x" + keccak(text=signature).hex()


def test_a_replaced_attempt_that_settled_on_chain_is_reported_against_its_invoice(tmp_path):
    """A 'failed' attempt that really settled, plus the retry that replaced it, is a double payment.

    The archived attempt must be compared like any record, so the finding names the invoice and says
    the books recorded a failure, rather than reporting an unknown settlement.
    """
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    store.update_payment(invoice_id, {"confirmation_status": "FAILED"}, "FAILED", "TEST_MARK_FAILED")
    replacement = {
        **payment,
        "payment_id": "0x" + "77" * 32,
        "idempotency_key": "replacement-key",
        "state": "AUTHORIZED",
        "confirmation_status": "NOT_SUBMITTED",
        "transaction_hash": None,
        "permit": {**payment["permit"], "payment_id": "0x" + "77" * 32},
    }
    store.create_payment(invoice_id, replacement, replaces_failed_payment_id=payment["payment_id"])

    report = reconcile(store, _settings(tmp_path), rpc=StubRpc(logs=[_log(payment)]))

    findings = [f for f in report.findings if f.kind == SETTLED_BUT_RECORDED_FAILED]
    assert report.ok is False
    assert [f.invoice_id for f in findings] == [invoice_id]


MAINNET = {**_MAINNET}


def test_a_mainnet_deployment_reconciles_against_a_mainnet_node(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)
    store.update_payment(
        invoice_id, {"permit": {**payment["permit"], "chain_id": 5_042}}, payment["state"], "TEST_SETUP"
    )
    mainnet_payment = store.get_payment(invoice_id)

    report = reconcile(store, _settings(tmp_path, **MAINNET), rpc=StubRpc(chain_id=5_042, logs=[_log(mainnet_payment)]))

    assert report.ok is True, _kinds(report)


def test_a_mainnet_deployment_refuses_a_testnet_node(tmp_path):
    workflow, store, invoice_id = _workflow(tmp_path)
    _settle(workflow, invoice_id)

    report = reconcile(store, _settings(tmp_path, **MAINNET), rpc=StubRpc(chain_id=5_042_002))

    assert _kinds(report) == {WRONG_CHAIN}


def test_a_testnet_record_on_a_mainnet_deployment_is_a_chain_mismatch(tmp_path):
    from arc_payables.reconcile import CHAIN_ID_MISMATCH

    workflow, store, invoice_id = _workflow(tmp_path)
    payment = _settle(workflow, invoice_id)

    report = reconcile(store, _settings(tmp_path, **MAINNET), rpc=StubRpc(chain_id=5_042, logs=[_log(payment)]))

    assert CHAIN_ID_MISMATCH in _kinds(report)


def test_the_comparison_waits_for_a_node_that_limits_requests(tmp_path, monkeypatch):
    """The public Arc node refuses quick requests in a row, and one refusal used to fail the whole run."""
    asked = []

    class Client:
        def __init__(self, url, *, patience=0.0):
            asked.append(patience)

        def call(self, method, params):
            raise RuntimeError("stop here")

    monkeypatch.setattr(reconcile_module, "RpcClient", Client)
    settings = _settings(tmp_path)
    reconcile_module.reconcile(SQLiteEvidenceStore(settings.database_path), settings)
    assert asked == [reconcile_module.RATE_LIMIT_PATIENCE]
    assert 10 <= asked[0] <= 60
