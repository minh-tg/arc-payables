"""Paying on Arc mainnet, against a local chain that carries mainnet's chain id (5042).

The real PaymentGuard bytecode, both executors and the full workflow run here; nothing touches a
real network. The same tests pin the refusals that keep testnet and mainnet apart: a permit is
signed for the configured network, and an executor refuses a node of the other one.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from mainnet_settings import MAINNET as _MAINNET
from mainnet_settings import simulate_clear_screening

from arc_payables.circle_adapter import CircleAdapterError, CircleDeveloperControlledWalletProvider
from arc_payables.currency import USDCOnlyConverter
from arc_payables.domain import USDC_SCALE, WorkflowState
from arc_payables.fake_circle import (
    DEFAULT_ENTITY_SECRET,
    DEFAULT_POLICY_KEY,
    AnvilChain,
    FakeCircleApi,
    FakeCircleState,
)
from arc_payables.frappe_adapter import FrappeAccountingConnector
from arc_payables.local_payment import LocalKeyPaymentProvider, LocalPaymentError
from arc_payables.mock_adapters import MockAccountingConnector
from arc_payables.policy import DeterministicPolicy
from arc_payables.security import EIP712PermitSigner
from arc_payables.seed import seed_demo
from arc_payables.service import APWorkflow
from arc_payables.settings import Settings
from arc_payables.store import SQLiteEvidenceStore

pytestmark = pytest.mark.skipif(not shutil.which("anvil"), reason="anvil (Foundry) is required")

SUPPLIER = "0x1111111111111111111111111111111111111111"

MAINNET = {**_MAINNET}


def _chain(chain_id: int):
    running = AnvilChain(chain_id=chain_id)
    running.__enter__()
    running.deploy_suite(EIP712PermitSigner(DEFAULT_POLICY_KEY).address)
    running.fund_native(running.wallet.address, 10**18)
    running.mint(running.wallet.address, 5_000 * USDC_SCALE)
    return running


@pytest.fixture(scope="module")
def mainnet():
    running = _chain(5_042)
    yield running
    running.__exit__(None, None, None)


@pytest.fixture(scope="module")
def testnet():
    running = _chain(5_042_002)
    yield running
    running.__exit__(None, None, None)


def _local_settings(chain, **overrides) -> Settings:
    return Settings(
        **{
            "_env_file": None,
            "payment_provider": "local",
            "accounting_provider": "mock",
            "local_payment_private_key": chain.wallet.key.hex(),
            "local_payment_guard_address": chain.guard_address,
            "local_payment_rpc_url": chain.url,
            "local_payment_receipt_timeout_seconds": 30,
            "permit_signing_private_key": DEFAULT_POLICY_KEY,
            **overrides,
        }
    )


def _workflow(tmp: Path, settings: Settings, provider):
    store = SQLiteEvidenceStore(tmp / "mainnet.sqlite3")
    store.initialize()
    legitimate_id, _ = seed_demo(store)
    workflow = APWorkflow(
        store,
        MockAccountingConnector(store),
        provider,
        provider.signer,
        DeterministicPolicy(settings, USDCOnlyConverter("USD")),
        settings,
    )
    return store, workflow, legitimate_id


def test_the_local_executor_pays_on_mainnet_with_a_mainnet_permit(tmp_path, mainnet):
    settings = _local_settings(mainnet, **MAINNET)
    provider = LocalKeyPaymentProvider(settings, EIP712PermitSigner(DEFAULT_POLICY_KEY))
    store, workflow, invoice_id = _workflow(tmp_path, settings, provider)
    before = mainnet.erc20_balance(SUPPLIER)

    workflow.evaluate(invoice_id)
    result = workflow.submit_payment(invoice_id)

    assert result["state"] == WorkflowState.ERP_RECORDED.value  # the injected mock ledger books it
    assert store.get_payment(invoice_id)["confirmation_status"] == "CONFIRMED"
    assert store.get_payment(invoice_id)["permit"]["chain_id"] == 5_042
    assert mainnet.erc20_balance(SUPPLIER) > before
    assert store.get_evidence_snapshot(invoice_id)["treasury"]["evidence_id"] == "treasury:arc-mainnet:usdc-balance"


def test_a_mainnet_executor_refuses_a_testnet_node(testnet):
    provider = LocalKeyPaymentProvider(_local_settings(testnet, **MAINNET), EIP712PermitSigner(DEFAULT_POLICY_KEY))
    with pytest.raises(LocalPaymentError, match="not Arc mainnet"):
        provider.get_balance()


def test_a_testnet_executor_refuses_a_mainnet_node(mainnet):
    provider = LocalKeyPaymentProvider(_local_settings(mainnet), EIP712PermitSigner(DEFAULT_POLICY_KEY))
    with pytest.raises(LocalPaymentError, match="not Arc Testnet"):
        provider.get_balance()


def _circle_settings(chain, api, **overrides) -> Settings:
    return Settings(
        **{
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
            **overrides,
        }
    )


def test_circle_pays_on_mainnet_from_an_arc_wallet(tmp_path, mainnet):
    api = FakeCircleApi(mainnet, FakeCircleState(expected_blockchain="ARC")).start()
    try:
        settings = _circle_settings(mainnet, api, **MAINNET)
        provider = CircleDeveloperControlledWalletProvider(settings, EIP712PermitSigner(DEFAULT_POLICY_KEY))
        store, workflow, invoice_id = _workflow(tmp_path, settings, provider)
        workflow.evaluate(invoice_id)
        assert workflow.submit_payment(invoice_id)["payment"]["confirmation_status"] == "CONFIRMED"
        assert store.get_payment(invoice_id)["permit"]["chain_id"] == 5_042
    finally:
        api.stop()


def test_circle_on_mainnet_refuses_a_testnet_wallet(mainnet):
    api = FakeCircleApi(mainnet, FakeCircleState(expected_blockchain="ARC-TESTNET")).start()
    try:
        provider = CircleDeveloperControlledWalletProvider(
            _circle_settings(mainnet, api, **MAINNET), EIP712PermitSigner(DEFAULT_POLICY_KEY)
        )
        with pytest.raises(CircleAdapterError, match="Arc mainnet wallet"):
            provider.get_balance()
    finally:
        api.stop()


def test_ledger_references_name_the_network():
    testnet = FrappeAccountingConnector(Settings(_env_file=None, payment_provider="circle"))
    mainnet = FrappeAccountingConnector(Settings(_env_file=None, payment_provider="circle", **MAINNET))
    assert testnet.payment_reference("0xab") == "ARC-TESTNET:0xab"
    assert mainnet.payment_reference("0xab") == "ARC:0xab"
    assert mainnet.fee_reference("0xab") == "ARC-FEE:0xab"


class _Args:
    def __init__(self, invoice, confirm, operator=None):
        self.invoice, self.confirm, self.operator = invoice, confirm, operator


def _live_run_workspace(tmp_path, chain):
    from decimal import Decimal

    settings = _local_settings(chain, **MAINNET, database_path=tmp_path / "live.sqlite3", min_reserve_usdc=Decimal("0"))
    store = SQLiteEvidenceStore(settings.database_path)
    store.initialize()
    store.bind_network("mainnet", 5_042, "Arc mainnet")  # a mainnet database starts empty and bound
    invoice_id, _ = seed_demo(store)
    return settings, store, invoice_id


@pytest.fixture
def mock_ledger(monkeypatch):
    """live-run builds its own app; give it the mock accounting connector that mainnet settings refuse."""
    from arc_payables import live_run
    from arc_payables.api import create_app

    def with_mock_ledger(settings):
        store = SQLiteEvidenceStore(settings.database_path)
        return create_app(settings=settings, store=store, accounting=MockAccountingConnector(store))

    monkeypatch.setattr(live_run, "create_app", with_mock_ledger)


def test_live_run_on_mainnet_refuses_to_pay_without_an_operator(tmp_path, mainnet, capsys):
    from arc_payables.live_run import run

    settings, store, invoice_id = _live_run_workspace(tmp_path, mainnet)

    assert run(_Args(invoice_id, confirm=True), settings=settings) == 2
    assert store.get_payment(invoice_id) is None
    assert "--operator" in capsys.readouterr().out


def test_live_run_on_mainnet_records_the_named_operator(tmp_path, mainnet, mock_ledger, monkeypatch):
    from arc_payables.live_run import run

    simulate_clear_screening(monkeypatch)
    settings, store, invoice_id = _live_run_workspace(tmp_path, mainnet)

    assert run(_Args(invoice_id, confirm=True, operator="Dana Ortiz"), settings=settings) == 0
    assert store.get_payment(invoice_id)["authorized_by"] == {
        "kind": "operator",
        "name": "Dana Ortiz",
        "via": "arc-payables-live-run",
    }


def test_a_mainnet_dry_run_needs_no_operator(tmp_path, mainnet, mock_ledger):
    from arc_payables.live_run import run

    settings, store, invoice_id = _live_run_workspace(tmp_path, mainnet)

    assert run(_Args(invoice_id, confirm=False), settings=settings) == 0
    assert store.get_payment(invoice_id) is None
