"""The local-key executor, against a real EVM running the real guard bytecode.

These exercise the same invariants as the Circle path, but with the payer key held locally:
exact payment, on-chain budget refusal, safe recovery after a crash, and a refusal to run
against anything that is not Arc Testnet.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from arc_payables.currency import USDCOnlyConverter
from arc_payables.domain import USDC_SCALE, WorkflowState
from arc_payables.fake_circle import DEFAULT_POLICY_KEY, SINGLE_EPOCH_LENGTH, AnvilChain
from arc_payables.local_payment import LocalKeyPaymentProvider, LocalPaymentError
from arc_payables.mock_adapters import MockAccountingConnector
from arc_payables.policy import DeterministicPolicy
from arc_payables.security import EIP712PermitSigner
from arc_payables.seed import APPROVED_WALLET, seed_demo
from arc_payables.service import APWorkflow, WorkflowError
from arc_payables.settings import Settings
from arc_payables.store import SQLiteEvidenceStore

SUPPLIER = APPROVED_WALLET
INVOICE_USDC = 250


@pytest.fixture(scope="module")
def chain():
    with AnvilChain() as running:
        running.deploy_suite(EIP712PermitSigner(DEFAULT_POLICY_KEY).address, epoch_length=SINGLE_EPOCH_LENGTH)
        running.fund_native(running.wallet.address, 10**18)
        running.fund_payments(5_000 * USDC_SCALE)
        yield running


def _settings(chain, **overrides) -> Settings:
    values = {
        "_env_file": None,
        "payment_provider": "local",
        "accounting_provider": "mock",
        "local_payment_private_key": chain.wallet.key.hex(),
        "local_payment_guard_address": chain.guard_address,
        "local_payment_rpc_url": chain.url,
        "local_payment_receipt_timeout_seconds": 30,
        "permit_signing_private_key": DEFAULT_POLICY_KEY,
    }
    values.update(overrides)
    return Settings(**values)


def _provider(chain, **overrides) -> LocalKeyPaymentProvider:
    settings = _settings(chain, **overrides)
    return LocalKeyPaymentProvider(settings, EIP712PermitSigner(DEFAULT_POLICY_KEY))


def _workflow(tmp: Path, chain, **overrides):
    settings = _settings(chain, **overrides)
    store = SQLiteEvidenceStore(tmp / "local.sqlite3")
    store.initialize()
    legitimate_id, _ = seed_demo(store)
    provider = LocalKeyPaymentProvider(settings, EIP712PermitSigner(DEFAULT_POLICY_KEY))
    workflow = APWorkflow(
        store,
        MockAccountingConnector(store),
        provider,
        provider.signer,
        DeterministicPolicy(settings, USDCOnlyConverter("USD")),
        settings,
    )
    return settings, store, provider, workflow, legitimate_id


def test_pays_the_supplier_exactly_and_reports_a_measured_fee(tmp_path, chain):
    settings, store, provider, workflow, invoice_id = _workflow(tmp_path, chain)
    try:
        before = chain.erc20_balance(SUPPLIER)
        workflow.evaluate(invoice_id)
        result = workflow.submit_payment(invoice_id)
        assert result["state"] == WorkflowState.ERP_RECORDED.value
        payment = result["payment"]
        assert payment["confirmation_status"] == "CONFIRMED"

        # Exactly the authorized amount reached the supplier, and nothing more.
        assert chain.erc20_balance(SUPPLIER) - before == INVOICE_USDC * USDC_SCALE
        assert payment["transaction_hash"].startswith("0x")

        # The expected fee is rebuilt from the receipt on the chain, so neither a wrong scale nor a dropped
        # operation can pass.
        stored = store.get_payment(invoice_id)
        operations = [
            (event["payload"]["stage"], event["payload"]["provider_transaction_id"])
            for event in store.events(invoice_id)
            if event["type"] == "PAYMENT_OPERATION_SUBMITTED"
        ]
        assert [stage for stage, _ in operations] == ["guard"], operations
        per_stage = {}
        for stage, tx_hash in operations:
            receipt = provider._wait_receipt(tx_hash)
            gas_wei = int(receipt["gasUsed"], 16) * int(receipt["effectiveGasPrice"], 16)
            per_stage[stage] = -(-gas_wei // 10**12)
        expected_units = sum(per_stage.values())
        assert int(stored["fee_units"]) == expected_units, per_stage
        assert stored["fee_breakdown"] == per_stage
        assert expected_units > 1, "a gas cost this size must not collapse to a single micro-USDC"

        assert chain.erc20_balance(chain.wallet.address) == 0, "the wallet never held the payment money"
        assert provider._guard_used(stored["permit"]["payment_id"]) is True
    finally:
        provider.close()


@pytest.mark.parametrize(
    ("gas_used", "price", "fee"),
    [
        ("0x5208", "0x3b9aca00", 21),
        ("0x5208", "0x0", 0),
        (None, "0x3b9aca00", None),
        ("0x5208", None, None),
        (None, None, None),
    ],
)
@pytest.mark.parametrize("left_out", [True, False], ids=["left out", "null"])
def test_a_fee_the_node_does_not_name_is_unknown_and_not_zero(chain, monkeypatch, gas_used, price, fee, left_out):
    receipt = {"status": "0x1", "gasUsed": gas_used, "effectiveGasPrice": price}
    if left_out:
        receipt = {name: value for name, value in receipt.items() if value is not None}
    provider = _provider(chain)
    try:
        monkeypatch.setattr(provider, "_wait_receipt", lambda tx_hash: receipt)
        monkeypatch.setattr(provider, "_price_from_transaction", lambda tx_hash: None)
        found = provider._status_from_receipt("0x" + "ab" * 32)
        assert (found.status.value, found.fee_units) == ("CONFIRMED", fee)
    finally:
        provider.close()


def test_a_price_missing_in_the_receipt_is_read_from_the_mined_transaction(tmp_path, chain, monkeypatch):
    _settings_, store, provider, workflow, invoice_id = _workflow(tmp_path, chain)
    try:
        workflow.evaluate(invoice_id)
        workflow.submit_payment(invoice_id)
        paid = store.get_payment(invoice_id)
        ask, change = provider._rpc, {}

        def rpc(method, params, **options):
            answer = ask(method, params, **options)
            if method == "eth_getTransactionReceipt":
                answer = {k: v for k, v in answer.items() if k not in {"effectiveGasPrice", "gasPrice"}}
            if method == "eth_getTransactionByHash":
                if change.get("fails"):
                    raise LocalPaymentError("the node is down")
                answer = {**answer, **change}
            return answer

        monkeypatch.setattr(provider, "_rpc", rpc)
        assert paid["fee_units"] > 1
        assert provider._status_from_receipt(paid["transaction_hash"]).fee_units == paid["fee_units"]
        # A node that is behind still shows the highest price the sender allowed, which is not what was paid.
        for case in ({"blockNumber": None}, {"fails": True}):
            change.clear()
            change.update(case)
            found = provider._status_from_receipt(paid["transaction_hash"])
            assert (found.status.value, found.fee_units) == ("CONFIRMED", None)
    finally:
        provider.close()


def test_a_payment_is_dated_by_its_block(tmp_path, chain, monkeypatch):
    _settings_, store, provider, workflow, invoice_id = _workflow(tmp_path, chain)
    try:
        workflow.evaluate(invoice_id)
        workflow.submit_payment(invoice_id)
        paid = store.get_payment(invoice_id)
        receipt = chain.rpc("eth_getTransactionReceipt", [paid["transaction_hash"]])
        block = chain.rpc("eth_getBlockByNumber", [receipt["blockNumber"], False])
        settled = provider.settled_at(paid["transaction_hash"])
        assert settled.timestamp() == int(block["timestamp"], 16)
        # A block ahead of this computer's clock counts as now.
        assert datetime.fromisoformat(paid["settled_at"]) <= settled or paid["settled_at"] == settled.isoformat()

        assert provider.settled_at("0x" + "ab" * 32) is None

        def down(method, params, **options):
            raise LocalPaymentError("the node is down")

        monkeypatch.setattr(provider, "_rpc", down)
        assert provider.settled_at(paid["transaction_hash"]) is None
    finally:
        provider.close()


def test_a_crash_after_broadcast_is_recovered_not_replayed(tmp_path, chain):
    settings, store, provider, workflow, invoice_id = _workflow(tmp_path, chain)
    try:
        workflow.evaluate(invoice_id)
        workflow.submit_payment(invoice_id)
        stored = store.get_payment(invoice_id)
        settled = chain.erc20_balance(SUPPLIER)

        # Simulate losing everything except the authorization: no transaction id was recorded.
        recovery_input = {**stored, "provider_transaction_id": None, "provider_stage": None}
        restarted = _provider(chain)
        try:
            inspected = restarted.inspect_payment(recovery_input)
            assert inspected.status.value == "CONFIRMED"
            assert inspected.transaction_hash == stored["transaction_hash"]
            # And a fresh submission finds the first one rather than paying twice.
            retried = restarted.submit_authorized(recovery_input)
            assert (retried.status.value, retried.transaction_hash) == ("CONFIRMED", stored["transaction_hash"])
            assert retried.fee_units == stored["fee_units"]
            assert chain.erc20_balance(SUPPLIER) == settled
        finally:
            restarted.close()
    finally:
        provider.close()


def test_a_replayed_permit_is_refused_by_the_guard(tmp_path, chain):
    settings, store, provider, workflow, invoice_id = _workflow(tmp_path, chain)
    try:
        workflow.evaluate(invoice_id)
        workflow.submit_payment(invoice_id)
        stored = store.get_payment(invoice_id)
        before = chain.erc20_balance(SUPPLIER)
        replay = provider.submit_authorized(stored)
        # Nothing is sent again. The answer names the transaction that paid.
        assert (replay.status.value, replay.transaction_hash) == ("CONFIRMED", stored["transaction_hash"])
        assert chain.erc20_balance(SUPPLIER) == before
    finally:
        provider.close()


def test_an_expired_permit_is_refused_without_spending_gas(tmp_path, chain):
    """A permit past its expiry is refused from chain state, before any transaction is sent."""
    from arc_payables.domain import ARC_TESTNET_CHAIN_ID, ARC_TESTNET_USDC, PaymentPermit

    settings, store, provider, workflow, invoice_id = _workflow(tmp_path, chain)
    try:
        workflow.evaluate(invoice_id)
        before = chain.erc20_balance(SUPPLIER)
        signer = EIP712PermitSigner(DEFAULT_POLICY_KEY)
        permit = PaymentPermit(
            payer=chain.wallet.address,
            token=ARC_TESTNET_USDC,
            recipient=SUPPLIER,
            amount_units=INVOICE_USDC * USDC_SCALE,
            evidence_hash="0x" + "ab" * 32,
            payment_id="0x" + "ef" * 32,
            expiry=1_600_000_000,  # long past
            chain_id=ARC_TESTNET_CHAIN_ID,
            guard_address=chain.guard_address,
        )
        payment = {
            "payment_id": permit.payment_id,
            "permit": permit.to_dict(),
            "signature": signer.sign(permit),
        }
        result = provider.submit_authorized(payment)
        assert result.status.value == "FAILED"
        assert result.failure_code == "PERMIT_EXPIRED"
        assert chain.erc20_balance(SUPPLIER) == before
    finally:
        provider.close()


def test_guard_budget_and_spend_are_read_back_off_the_chain(tmp_path, chain):
    """The treasury screen's guard bar shows the chain's own numbers, not the demo defaults."""

    provider = _provider(chain)
    try:
        limits = provider.guard_limits()
        assert limits["per_payment_cap"] == 1_000 * USDC_SCALE
        assert limits["epoch_cap"] == 10_000 * USDC_SCALE
        assert limits["recipient_epoch_cap"] == 5_000 * USDC_SCALE
        assert limits["paused"] == 0
        # The module-scoped chain is shared with other tests that pay through it, so the
        # assertion is growth, not zero: whatever was already counted, one more payment lands.
        before = provider.guard_epoch_spent()
        assert before is not None and before >= 0

        settings, store, _, workflow, invoice_id = _workflow(tmp_path, chain)
        live_provider = LocalKeyPaymentProvider(settings, EIP712PermitSigner(DEFAULT_POLICY_KEY))
        try:
            workflow.evaluate(invoice_id)
            workflow.submit_payment(invoice_id)
            assert live_provider.guard_epoch_spent() == before + INVOICE_USDC * USDC_SCALE
            # The refusal tests read the budget this way, so it has to see a payment that did land.
            assert chain.epoch_spent() == before + INVOICE_USDC * USDC_SCALE
        finally:
            live_provider.close()
    finally:
        provider.close()


def test_a_stop_during_the_last_checks_keeps_the_payment_back(tmp_path, chain, monkeypatch):
    settings, store, provider, workflow, invoice_id = _workflow(tmp_path, chain)
    try:
        before = chain.erc20_balance(SUPPLIER)
        simulate = provider._simulate

        def stop_then_simulate(call_data):
            workflow.stop_payments({"reviewer": "Dana"})
            return simulate(call_data)

        monkeypatch.setattr(provider, "_simulate", stop_then_simulate)
        workflow.evaluate(invoice_id)
        workflow.submit_payment(invoice_id)
        payment = store.get_payment(invoice_id)
        assert payment["withheld_reason"] == "WITHHELD_STOPPED"
        assert chain.erc20_balance(SUPPLIER) == before

        monkeypatch.setattr(provider, "_simulate", simulate)
        workflow.allow_payments({"reviewer": "Dana"})
        assert workflow.reconcile_payment(invoice_id)["state"] == WorkflowState.ERP_RECORDED.value
        assert chain.erc20_balance(SUPPLIER) - before == INVOICE_USDC * USDC_SCALE
    finally:
        provider.close()


def test_a_paused_guard_is_refused_before_anything_is_sent(tmp_path, chain):
    """The pause control exists so an incident can be stopped without redeploying the guard."""
    settings, store, provider, workflow, invoice_id = _workflow(tmp_path, chain)
    try:
        workflow.evaluate(invoice_id)
        before = chain.erc20_balance(SUPPLIER)
        spent_before = chain.epoch_spent()
        chain.set_guard_paused(True)
        try:
            assert provider._guard_paused() is True
            permit = _fresh_permit(chain)
            result = provider.submit_authorized(permit)
            assert result.status.value == "FAILED"
            assert result.failure_code == "GUARD_PAUSED"
            # Nothing moved and no budget was consumed, which is the point of refusing early.
            assert chain.erc20_balance(SUPPLIER) == before
            assert chain.guard_used(permit["payment_id"]) is False
            assert chain.epoch_spent() == spent_before
            # The contract's own answer is named too, if the pause comes right after the app looked.
            provider.guard_precondition_failure = lambda _permit: None
            assert provider.submit_authorized(permit).failure_code == "GUARD_PAUSED"
        finally:
            chain.set_guard_paused(False)
        assert provider._guard_paused() is False
    finally:
        provider.close()


def _fresh_permit(chain) -> dict:
    """A signed, authorized payment that has not been submitted."""
    from arc_payables.domain import ARC_TESTNET_CHAIN_ID, ARC_TESTNET_USDC, PaymentPermit

    signer = EIP712PermitSigner(DEFAULT_POLICY_KEY)
    permit = PaymentPermit(
        payer=chain.wallet.address,
        token=ARC_TESTNET_USDC,
        recipient=SUPPLIER,
        amount_units=INVOICE_USDC * USDC_SCALE,
        evidence_hash="0x" + "cc" * 32,
        payment_id="0x" + "dd" * 32,
        expiry=2_000_000_000,
        chain_id=ARC_TESTNET_CHAIN_ID,
        guard_address=chain.guard_address,
    )
    return {
        "payment_id": permit.payment_id,
        "permit": permit.to_dict(),
        "signature": signer.sign(permit),
    }


def test_on_chain_budget_refuses_a_payment_the_policy_approves(tmp_path, monkeypatch):
    """The policy allows 250 USDC; a 100 USDC contract cap refuses it, naming the cap."""
    with AnvilChain() as bounded:
        bounded.deploy_suite(
            EIP712PermitSigner(DEFAULT_POLICY_KEY).address,
            per_payment_cap=100 * USDC_SCALE,
            epoch_cap=500 * USDC_SCALE,
            recipient_epoch_cap=500 * USDC_SCALE,
            epoch_length=SINGLE_EPOCH_LENGTH,
        )
        bounded.fund_native(bounded.wallet.address, 10**18)
        bounded.fund_payments(5_000 * USDC_SCALE)
        settings, store, provider, workflow, invoice_id = _workflow(tmp_path, bounded)
        try:
            evaluated = workflow.evaluate(invoice_id)
            assert evaluated["state"] == WorkflowState.ELIGIBLE.value
            assert settings.max_invoice_usdc == Decimal("1000")
            before = bounded.erc20_balance(SUPPLIER)

            with pytest.raises(WorkflowError) as refused:
                workflow.submit_payment(invoice_id)
            assert refused.value.code == "above_contract_limit"
            assert store.get_payment(invoice_id) is None, "nothing is authorized, so nothing has to be retried"

            # Without the app's questions, the contract itself still refuses it.
            monkeypatch.setattr(provider, "contract_refusal", lambda _recipient, _units, _seen: None)
            monkeypatch.setattr(provider, "guard_precondition_failure", lambda _permit: None)
            result = workflow.submit_payment(invoice_id)

            assert result["state"] == WorkflowState.FAILED.value
            assert result["payment"]["failure_code"] == "GUARD_PER_PAYMENT_CAP_EXCEEDED"
            assert bounded.erc20_balance(SUPPLIER) == before
            assert bounded.epoch_spent() == 0
            assert store.get_payment(invoice_id)["erp_status"] != "RECORDED"
        finally:
            provider.close()


def test_insufficient_balance_fails_before_broadcasting(tmp_path, chain):
    settings, store, provider, workflow, invoice_id = _workflow(tmp_path, chain)
    try:
        workflow.evaluate(invoice_id)
        before = chain.erc20_balance(SUPPLIER)
        chain.withdraw(chain.erc20_balance(chain.guard_address))
        try:
            from arc_payables.domain import ARC_TESTNET_CHAIN_ID, ARC_TESTNET_USDC, PaymentPermit

            permit = PaymentPermit(
                payer=chain.wallet.address,
                token=ARC_TESTNET_USDC,
                recipient=SUPPLIER,
                amount_units=INVOICE_USDC * USDC_SCALE,
                evidence_hash="0x" + "ab" * 32,
                payment_id="0x" + "cd" * 32,
                expiry=2_000_000_000,
                chain_id=ARC_TESTNET_CHAIN_ID,
                guard_address=chain.guard_address,
            )
            payment = {
                "payment_id": permit.payment_id,
                "permit": permit.to_dict(),
                "signature": EIP712PermitSigner(DEFAULT_POLICY_KEY).sign(permit),
            }
            result = provider.submit_authorized(payment)
            assert result.status.value == "FAILED"
            assert result.failure_code == "INSUFFICIENT_USDC_BALANCE"
            # Nothing was broadcast, so the supplier balance is untouched.
            assert chain.erc20_balance(SUPPLIER) == before
        finally:
            chain.fund_payments(5_000 * USDC_SCALE)
    finally:
        provider.close()


def test_refuses_a_node_that_is_not_arc_testnet(tmp_path):
    """A mistyped RPC URL must not silently send a payment to another chain."""
    with AnvilChain(chain_id=31_337) as other:
        other.deploy_suite(EIP712PermitSigner(DEFAULT_POLICY_KEY).address)
        other.fund_native(other.wallet.address, 10**18)
        provider = _provider(other)
        try:
            with pytest.raises(LocalPaymentError, match="not Arc Testnet"):
                provider.get_balance()
        finally:
            provider.close()


def test_reported_budget_shrinks_after_a_payment(tmp_path, chain):
    settings, store, provider, workflow, invoice_id = _workflow(tmp_path, chain)
    try:
        before = provider.remaining_budget(SUPPLIER)
        assert before is not None and before > 0
        workflow.evaluate(invoice_id)
        workflow.submit_payment(invoice_id)
        after = provider.remaining_budget(SUPPLIER)
        assert after == before - INVOICE_USDC * USDC_SCALE
    finally:
        provider.close()


def test_incomplete_local_configuration_fails_closed(tmp_path):
    from fastapi.testclient import TestClient

    from arc_payables.api import create_app
    from arc_payables.runtime import DisabledPaymentProvider

    settings = Settings(
        _env_file=None,
        database_path=tmp_path / "unconfigured.sqlite3",
        payment_provider="local",
        api_key="test-key",
    )
    app = create_app(settings=settings)
    assert isinstance(app.state.workflow.payment_provider, DisabledPaymentProvider)
    response = TestClient(app).get("/ready")
    assert response.status_code == 503
    assert response.json()["detail"]["payment_provider_configured"] is False


def test_native_gas_is_converted_to_six_decimal_units():
    """Arc reports gas in 18-decimal USDC while the token has 6 decimals.

    Getting this wrong by a factor of 10**6 turns a real fee into "1", which is exactly what the
    first live Arc Testnet payment reported. The numbers below are a real receipt's.
    """
    convert = LocalKeyPaymentProvider._fee_units
    # A real Arc Testnet receipt: 166,096 gas at 21 gwei.
    assert convert(3_488_016_000_000_000) == 3489  # 0.003488016 USDC, rounded up
    assert convert(10**12) == 1  # the smallest representable unit
    assert convert(10**12 - 1) == 1  # rounded up, never down to zero
    assert convert(1) == 1
    assert convert(0) == 0
