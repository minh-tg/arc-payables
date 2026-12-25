"""End-to-end Circle/Arc path with no credentials.

These tests exercise the real ``CircleDeveloperControlledWalletProvider``, the real
``PaymentVault`` bytecode and a real EVM (anvil, chain id 5042002) through the full AP
workflow. Nothing here touches Circle, Arc Testnet, or any real funds.
"""

from __future__ import annotations

import time
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from arc_payables.api import create_app
from arc_payables.circle_adapter import CircleAdapterError, CircleDeveloperControlledWalletProvider
from arc_payables.currency import USDCOnlyConverter
from arc_payables.domain import (
    ARC_TESTNET_CHAIN_ID,
    ARC_TESTNET_USDC,
    USDC_SCALE,
    PaymentPermit,
    PaymentStatus,
    WorkflowState,
)
from arc_payables.fake_circle import (
    DEFAULT_ENTITY_SECRET,
    DEFAULT_POLICY_KEY,
    SINGLE_EPOCH_LENGTH,
    AnvilChain,
    FakeCircleApi,
    FakeCircleState,
)
from arc_payables.mock_adapters import MockAccountingConnector
from arc_payables.policy import DeterministicPolicy
from arc_payables.security import EIP712PermitSigner
from arc_payables.seed import seed_demo
from arc_payables.service import APWorkflow, WorkflowError
from arc_payables.settings import Settings
from arc_payables.store import SQLiteEvidenceStore

pytestmark = pytest.mark.skipif(
    not __import__("shutil").which("anvil"),
    reason="anvil (Foundry) is required for the credential-free Arc executor",
)

SUPPLIER = "0x1111111111111111111111111111111111111111"


@pytest.fixture(scope="module")
def chain():
    with AnvilChain() as running:
        running.deploy_suite(EIP712PermitSigner(DEFAULT_POLICY_KEY).address)
        running.fund_native(running.wallet.address, 10**18)
        running.fund_payments(5_000 * USDC_SCALE)
        yield running


@pytest.fixture
def circle(chain):
    api = FakeCircleApi(chain, FakeCircleState()).start()
    try:
        yield api
    finally:
        api.stop()
        if chain.token_address:
            # Keep each test's balance predictable.
            chain.fund_payments(5_000 * USDC_SCALE)


class _RefundableError(Exception):
    """Test-only helper so pytest prints a useful message."""


def _settings(chain, api, **overrides) -> Settings:
    values = {
        "_env_file": None,
        "payment_provider": "circle",
        "accounting_provider": "mock",
        "circle_api_key": "fake-circle-key",
        "circle_entity_secret": DEFAULT_ENTITY_SECRET,
        "circle_wallet_id": api.state.wallet_id,
        "circle_wallet_address": chain.wallet.address,
        "circle_guard_address": chain.guard_address,
        "circle_api_base_url": api.base_url,
        "circle_rpc_url": chain.url,
        "permit_signing_private_key": DEFAULT_POLICY_KEY,
        "circle_confirmation_timeout_seconds": 30,
        "circle_poll_interval_seconds": 0.05,
    }
    values.update(overrides)
    return Settings(**values)


def _provider(chain, api, **overrides) -> CircleDeveloperControlledWalletProvider:
    settings = _settings(chain, api, **overrides)
    return CircleDeveloperControlledWalletProvider(settings, EIP712PermitSigner(settings.permit_signing_private_key))


def _workflow(tmp: Path, chain, api, *, failure_injection=False, **overrides):
    settings = _settings(chain, api, **overrides)
    store = SQLiteEvidenceStore(tmp / "circle.sqlite3")
    store.initialize()
    legitimate_id, suspicious_id = seed_demo(store)
    provider = CircleDeveloperControlledWalletProvider(settings, EIP712PermitSigner(DEFAULT_POLICY_KEY))
    workflow = APWorkflow(
        store,
        MockAccountingConnector(store),
        provider,
        provider.signer,
        DeterministicPolicy(settings, USDCOnlyConverter("USD")),
        settings,
    )
    return settings, store, provider, workflow, legitimate_id, suspicious_id


# --------------------------------------------------------------------------------------
# The adapter against the emulated Circle API
# --------------------------------------------------------------------------------------


def test_adapter_reads_balance_and_verifies_the_guard_and_wallet(chain, circle):
    provider = _provider(chain, circle)
    snapshot = provider.get_balance()
    assert snapshot.balance_units == chain.erc20_balance(chain.guard_address) > 0
    assert provider._wallet_verified is True
    # Guard verification reads policySigner() and paymentToken() and compares both onsite.
    provider._verify_guard()
    assert provider._guard_verified is True

    wrong = _provider(chain, circle, permit_signing_private_key="0x" + "99" * 32)
    with pytest.raises(CircleAdapterError, match="signer or token"):
        wrong._verify_guard()


def test_adapter_rejects_a_non_arc_chain_id():
    with AnvilChain(chain_id=1) as wrong_chain:
        wrong_chain.deploy_suite(EIP712PermitSigner(DEFAULT_POLICY_KEY).address)
        wrong_chain.fund_native(wrong_chain.wallet.address, 10**18)
        api = FakeCircleApi(wrong_chain, FakeCircleState()).start()
        try:
            provider = _provider(wrong_chain, api)
            with pytest.raises(CircleAdapterError, match="not Arc Testnet"):
                provider.get_balance()
        finally:
            api.stop()


def test_adapter_requires_a_circle_sca_wallet(chain, circle):
    provider = _provider(chain, circle)
    provider._wallet_verified = False
    circle.state.account_type = "EOA"
    with pytest.raises(CircleAdapterError, match="explicitly identified as a Circle SCA"):
        provider.get_balance()
    circle.state.account_type = "SCA"


def test_entity_secret_is_encrypted_with_rsa_oaep_per_request(chain, circle):
    provider = _provider(chain, circle)
    first = provider._fresh_entity_secret_ciphertext()
    second = provider._fresh_entity_secret_ciphertext()
    # Freshness: Circle requires a new ciphertext for each mutating request.
    assert first != second
    assert circle.decrypt_entity_secret(first) == DEFAULT_ENTITY_SECRET


# --------------------------------------------------------------------------------------
# Full payment path through the real guard contract
# --------------------------------------------------------------------------------------


def test_payment_executes_through_the_real_guard_and_settles_the_supplier(tmp_path, chain, circle):
    settings, store, provider, workflow, invoice_id, _ = _workflow(tmp_path, chain, api=circle)
    start_contract = chain.erc20_balance(chain.guard_address)
    start_supplier = chain.erc20_balance(SUPPLIER)

    assert workflow.evaluate(invoice_id)["decision"]["action"] == "PAY_NOW"
    result = workflow.submit_payment(invoice_id)

    assert result["state"] == WorkflowState.ERP_RECORDED.value
    payment = result["payment"]
    assert payment["confirmation_status"] == "CONFIRMED"
    assert payment["fee_units"] == circle.state.fee_units
    assert payment["fee_breakdown"] == {"guard": circle.state.fee_units}

    # The supplier received exactly the authorized amount; we paid the fee on top of it.
    assert chain.erc20_balance(SUPPLIER) - start_supplier == 250 * USDC_SCALE
    assert start_contract - chain.erc20_balance(chain.guard_address) == 250 * USDC_SCALE

    stored = store.get_payment(invoice_id)
    assert stored["permit"]["recipient"] == SUPPLIER
    assert stored["permit"]["amount_units"] == 250 * USDC_SCALE
    assert stored["permit"]["chain_id"] == ARC_TESTNET_CHAIN_ID
    assert stored["permit"]["guard_address"] == chain.guard_address
    # Replay protection consumed the payment id on chain.
    assert chain.guard_used(stored["permit"]["payment_id"]) is True

    # One contract call, and the wallet itself never held or approved anything.
    assert len(circle.state.submitted_calls) == 1
    assert chain.erc20_balance(chain.wallet.address) == 0


def test_a_stop_reaches_circle_before_the_money_moves(tmp_path, chain, circle, monkeypatch):
    """Someone stops payments during the last checks. The payment itself is never requested."""
    _, store, provider, workflow, invoice_id, _ = _workflow(tmp_path, chain, api=circle)
    before = chain.erc20_balance(SUPPLIER)
    was_used = provider._guard_used

    def stop_then_ask(*asked):
        workflow.stop_payments({"reviewer": "Dana"})
        return was_used(*asked)

    workflow.evaluate(invoice_id)
    monkeypatch.setattr(provider, "_guard_used", stop_then_ask)
    held = workflow.submit_payment(invoice_id)
    monkeypatch.setattr(provider, "_guard_used", was_used)
    payment = store.get_payment(invoice_id)
    assert (held["state"], payment["withheld_reason"]) == ("NEEDS_RECONCILIATION", "WITHHELD_STOPPED")
    workflow.reconcile_payment(invoice_id)
    assert circle.state.submitted_calls == []
    assert chain.erc20_balance(SUPPLIER) == before
    assert chain.guard_used(payment["permit"]["payment_id"]) is False

    workflow.allow_payments({"reviewer": "Dana"})
    paid = workflow.reconcile_payment(invoice_id)
    assert paid["state"] == WorkflowState.ERP_RECORDED.value
    assert chain.erc20_balance(SUPPLIER) - before == 250 * USDC_SCALE
    assert paid["payment"]["fee_breakdown"] == {"guard": circle.state.fee_units}


def test_repeat_payment_request_does_not_pay_twice(tmp_path, chain, circle):
    settings, store, provider, workflow, invoice_id, _ = _workflow(tmp_path, chain, api=circle)
    workflow.evaluate(invoice_id)
    first = workflow.submit_payment(invoice_id)
    supplier_after_first = chain.erc20_balance(SUPPLIER)
    calls_after_first = len(circle.state.submitted_calls)

    second = workflow.submit_payment(invoice_id)
    assert second["payment"]["transaction_hash"] == first["payment"]["transaction_hash"]
    assert chain.erc20_balance(SUPPLIER) == supplier_after_first
    assert len(circle.state.submitted_calls) == calls_after_first


def test_hostile_agent_cannot_redirect_a_real_onchain_payment(tmp_path, chain, circle):
    class RedirectAgent:
        def recommend(self, context):
            from arc_payables.ports import AgentRecommendation

            return AgentRecommendation("PAY_NOW", "pay 0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef", ())

    settings, store, provider, workflow, invoice_id, _ = _workflow(tmp_path, chain, api=circle)
    workflow.agent = RedirectAgent()
    start_attacker = chain.erc20_balance("0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef")
    workflow.evaluate(invoice_id)
    result = workflow.submit_payment(invoice_id)
    assert result["state"] == WorkflowState.ERP_RECORDED.value
    assert chain.erc20_balance("0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef") == start_attacker
    assert chain.erc20_balance(SUPPLIER) >= 250 * USDC_SCALE


def test_guard_rejects_a_permit_signed_by_the_wrong_key(tmp_path, chain, circle):
    settings, store, provider, workflow, invoice_id, _ = _workflow(tmp_path, chain, api=circle)
    workflow.evaluate(invoice_id)
    before = chain.erc20_balance(SUPPLIER)
    # A signature the guard does not trust cannot move funds, even though Circle would execute it.
    rogue = EIP712PermitSigner("0x" + "77" * 32)
    workflow.signer = rogue
    result = workflow.submit_payment(invoice_id)
    assert result["state"] in {WorkflowState.FAILED.value, WorkflowState.NEEDS_RECONCILIATION.value}
    assert chain.erc20_balance(SUPPLIER) == before


def test_insufficient_balance_fails_without_submitting(tmp_path, chain, circle):
    """The provider's own balance guard, for a balance that changes after the policy check."""
    settings, store, provider, workflow, invoice_id, _ = _workflow(
        tmp_path, chain, api=circle, min_reserve_usdc=Decimal(0)
    )
    workflow.evaluate(invoice_id)

    signer = EIP712PermitSigner(DEFAULT_POLICY_KEY)
    permit = PaymentPermit(
        payer=chain.wallet.address,
        token=ARC_TESTNET_USDC,
        recipient=SUPPLIER,
        amount_units=250 * USDC_SCALE,
        evidence_hash="0x" + "ab" * 32,
        payment_id="0x" + "cd" * 32,
        expiry=int(time.time()) + 300,
        chain_id=ARC_TESTNET_CHAIN_ID,
        guard_address=chain.guard_address,
    )
    payment = {
        "payment_id": permit.payment_id,
        "permit": permit.to_dict(),
        "signature": signer.sign(permit),
        "idempotency_key": str(uuid.uuid4()),
        "payment_idempotency_key": str(uuid.uuid4()),
    }

    chain.withdraw(chain.erc20_balance(chain.guard_address))
    try:
        result = provider.submit_authorized(payment)
        assert result.status == PaymentStatus.FAILED
        assert result.failure_code == "INSUFFICIENT_USDC_BALANCE"
        # Nothing was submitted to Circle, so no funds could move.
        assert circle.state.submitted_calls == []
        assert chain.guard_used(permit.payment_id) is False
    finally:
        chain.fund_payments(5_000 * USDC_SCALE)


def test_on_chain_budget_cannot_be_exceeded_by_the_backend(tmp_path, monkeypatch):
    """The backend's own policy allows this payment; the contract's budget refuses it.

    The invoice is 250 USDC and the policy's automatic limit is 1,000 USDC, so nothing in
    software objects. The deployed guard caps a single payment at 100 USDC, so the transfer
    must revert, no funds may move and no budget may be consumed. This is the invariant that
    makes the agent's authority bounded by something it cannot talk past.
    """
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
        api = FakeCircleApi(bounded, FakeCircleState()).start()
        try:
            settings, store, provider, workflow, invoice_id, _ = _workflow(tmp_path, bounded, api)
            evaluated = workflow.evaluate(invoice_id)
            assert evaluated["state"] == WorkflowState.ELIGIBLE.value
            assert settings.max_invoice_usdc == Decimal("1000")

            with pytest.raises(WorkflowError) as refused:
                workflow.submit_payment(invoice_id)
            assert refused.value.code == "above_contract_limit"
            assert store.get_payment(invoice_id) is None, "nothing is authorized, so nothing has to be retried"

            # A backend that doesn't ask first: the on-chain cap wins, unpaid, and the budget is untouched.
            monkeypatch.setattr(provider, "contract_refusal", lambda _recipient, _units, _seen: None)
            monkeypatch.setattr(provider, "guard_precondition_failure", lambda _permit: None)
            result = workflow.submit_payment(invoice_id)
            assert result["state"] == WorkflowState.FAILED.value
            assert result["payment"]["confirmation_status"] == "FAILED"
            assert result["payment"]["failure_code"].startswith("CIRCLE_")
            assert result["payment"]["erp_status"] != "RECORDED"
            assert bounded.erc20_balance(SUPPLIER) == 0
            assert bounded.epoch_spent() == 0
            assert store.get_payment(invoice_id)["confirmation_status"] == "FAILED"
        finally:
            api.stop()


def test_a_paused_contract_is_shown_and_nothing_is_tried(tmp_path, chain, circle):
    from fastapi.testclient import TestClient

    from arc_payables import worker

    settings, store, provider, workflow, invoice_id, _ = _workflow(
        tmp_path, chain, circle, api_key="test-api-key", auth_mode="testnet_tokens"
    )
    app = create_app(settings=settings, store=store, accounting=workflow.accounting, payment_provider=provider)
    headers = {"X-API-Key": "test-api-key"}
    with TestClient(app) as client:
        codes = lambda: {item["code"] for item in client.get("/attention", headers=headers).json()["items"]}  # noqa: E731
        paused = lambda: client.get("/setup", headers=headers).json()["guard"]["contract_paused"]  # noqa: E731
        caps = client.get("/forecast", headers=headers).json()["guard_caps_usdc"]
        assert (caps["per_payment"], caps["epoch"], caps["recipient_epoch"]) == (1_000, 10_000, 5_000)
        assert ("guard_paused" in codes(), paused()) == (False, False)
        workflow.evaluate(invoice_id)

        chain.set_guard_paused(True)
        try:
            assert ("guard_paused" in codes(), paused()) == (True, True)
            answer = client.post(f"/invoices/{invoice_id}/payment", headers=headers)
            assert (answer.status_code, answer.json()["error"]["code"]) == (409, "guard_paused")

            report = worker.run_pass(workflow, autopay=True)
            step = next(step for step in report.steps if step.name == "autopay")
            assert (step.ok, step.acted, step.detail["stopped_reason"]) == (True, 0, "guard_paused")
            observed = next(step for step in report.steps if step.name == "observe").detail["guard"]
            assert (observed["paused"], observed["per_payment_cap"]) == (1, 1_000)
            assert store.get_payment(invoice_id) is None
            assert not circle.state.transactions
        finally:
            chain.set_guard_paused(False)

        # Nobody has to clear a failed payment first.
        assert workflow.submit_payment(invoice_id)["payment"]["confirmation_status"] == "CONFIRMED"


def test_an_abandoned_chain_does_not_leave_an_evm_behind():
    """A killed or errored run cannot use a context manager, so stopping must not depend on one."""
    import gc

    abandoned = AnvilChain()
    abandoned.start()
    process = abandoned.process
    assert process is not None and process.poll() is None

    del abandoned
    gc.collect()

    process.wait(timeout=10)
    assert process.poll() is not None, "the local EVM outlived the chain that started it"


def test_lost_submission_response_never_double_pays_and_reconciles(tmp_path, chain, circle):
    circle.state.lose_first_submission_response = True
    settings, store, provider, workflow, invoice_id, _ = _workflow(tmp_path, chain, api=circle)
    workflow.evaluate(invoice_id)
    before = chain.erc20_balance(SUPPLIER)

    first = workflow.submit_payment(invoice_id)
    # The broadcast may have happened but the response was lost, so the first attempt must not
    # silently claim success.
    assert first["state"] == WorkflowState.NEEDS_RECONCILIATION.value
    assert first["payment"]["confirmation_status"] == "UNCERTAIN"

    # Retries reconcile through the provider's idempotency key and the on-chain payment id
    # rather than broadcasting again.
    second = workflow.submit_payment(invoice_id)
    third = workflow.submit_payment(invoice_id)

    # Whatever the retries concluded, the supplier was paid exactly one invoice amount, and
    # any reported settlement is backed by a mined transaction.
    assert chain.erc20_balance(SUPPLIER) - before == 250 * USDC_SCALE
    for result in (second, third):
        if result["state"] == WorkflowState.ERP_RECORDED.value:
            receipt = chain.receipt(result["payment"]["transaction_hash"])
            assert receipt and receipt["status"] == "0x1"
            break
    else:
        assert second["state"] == WorkflowState.NEEDS_RECONCILIATION.value


def test_a_payment_whose_answer_from_circle_got_lost_is_found_and_not_sent_again(tmp_path, chain, circle):
    circle.state.fail_first_submission_with = 503
    settings, store, provider, workflow, invoice_id, _ = _workflow(tmp_path, chain, api=circle)
    workflow.evaluate(invoice_id)
    before = chain.erc20_balance(SUPPLIER)
    result = workflow.submit_payment(invoice_id)
    assert result["state"] == WorkflowState.NEEDS_RECONCILIATION.value
    assert result["payment"]["confirmation_status"] == "UNCERTAIN"
    assert result["payment"]["failure_code"]
    # Circle did send it, only its answer was lost. It knows the payment by our number, so nothing is sent again.
    assert chain.erc20_balance(SUPPLIER) - before == 250 * USDC_SCALE
    found = workflow.reconcile_payment(invoice_id)
    assert found["state"] == WorkflowState.ERP_RECORDED.value
    assert found["payment"]["provider_transaction_id"] and found["payment"]["fee_units"] == circle.state.fee_units
    workflow.submit_payment(invoice_id)
    assert chain.erc20_balance(SUPPLIER) - before == 250 * USDC_SCALE
    assert len(circle.state.submitted_calls) == 1


def test_idempotency_keys_are_uuid_v4_and_reused_across_retries(tmp_path, chain, circle):
    import uuid

    settings, store, provider, workflow, invoice_id, _ = _workflow(tmp_path, chain, api=circle)
    workflow.evaluate(invoice_id)
    workflow.submit_payment(invoice_id)
    stored = store.get_payment(invoice_id)
    for key in (
        "idempotency_key",
        "payment_idempotency_key",
    ):
        assert uuid.UUID(stored[key]).version == 4
    assert stored["payment_idempotency_key"] in circle.state.idempotency_keys


# --------------------------------------------------------------------------------------
# The API can run the whole flow against the executor
# --------------------------------------------------------------------------------------


def test_api_flow_against_the_executor_reports_a_real_transaction(tmp_path, chain, circle):
    from fastapi.testclient import TestClient

    settings, store, provider, workflow, invoice_id, suspicious_id = _workflow(
        tmp_path, chain, api=circle, api_key="test-api-key", auth_mode="testnet_tokens"
    )
    client = TestClient(
        create_app(settings=settings, store=store, accounting=workflow.accounting, payment_provider=provider)
    )
    headers = {"X-API-Key": "test-api-key"}

    ready = client.get("/ready")
    assert ready.status_code == 200
    assert ready.json()["chain_id"] == ARC_TESTNET_CHAIN_ID
    assert ready.json()["payment_provider_configured"] is True

    # A vendor-integrated deployment refuses write endpoints without API credentials.
    unauthorized = client.post(f"/invoices/{invoice_id}/evaluate")
    assert unauthorized.status_code == 401

    assert client.post(f"/invoices/{invoice_id}/evaluate", headers=headers).json()["state"] == "ELIGIBLE"
    paid = client.post(f"/invoices/{invoice_id}/payment", headers=headers).json()
    assert paid["state"] == "ERP_RECORDED"
    tx_hash = paid["payment"]["transaction_hash"]
    assert tx_hash.startswith("0x") and len(tx_hash) == 66
    assert chain.receipt(tx_hash)["status"] == "0x1"

    # The suspicious capture is still stopped.
    client.post(f"/invoices/{suspicious_id}/evaluate", headers=headers)
    assert client.post(f"/invoices/{suspicious_id}/payment", headers=headers).status_code == 409
