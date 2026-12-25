"""The app and the payment contract together: old contracts, open payments after a change, theft, and gas."""

from __future__ import annotations

import json
import shutil
import socket
import time

import httpx
import pytest
from eth_account import Account
from fastapi.testclient import TestClient

from arc_payables import fake_circle
from arc_payables.alerting import evaluate_alerts
from arc_payables.api import create_app
from arc_payables.attention import build_attention
from arc_payables.circle_adapter import CircleAdapterError, CircleDeveloperControlledWalletProvider
from arc_payables.domain import ARC_TESTNET_CHAIN_ID, ARC_TESTNET_USDC, USDC_SCALE, PaymentPermit, PaymentStatus
from arc_payables.evm import OLD_CONTRACT, TREASURER_IS_THE_WALLET, contract_problem, encode_permit_call, selector
from arc_payables.fake_circle import (
    DEFAULT_ENTITY_SECRET,
    DEFAULT_POLICY_KEY,
    AnvilChain,
    FakeCircleApi,
    FakeCircleState,
    FakeExecutorError,
    _word,
)
from arc_payables.local_payment import LocalKeyPaymentProvider, LocalPaymentError
from arc_payables.metrics import collect, render
from arc_payables.mock_adapters import MockPaymentProvider
from arc_payables.security import EIP712PermitSigner
from arc_payables.settings import Settings

pytestmark = pytest.mark.skipif(not shutil.which("anvil"), reason="anvil (Foundry) is required")

SUPPLIER = "0x1111111111111111111111111111111111111111"
THIEF = "0x000000000000000000000000000000000000dEaD"
SIGNER = EIP712PermitSigner(DEFAULT_POLICY_KEY)


@pytest.fixture(scope="module")
def chain():
    with AnvilChain() as running:
        running.deploy_suite(SIGNER.address)
        running.fund_native(running.wallet.address, 10**18)
        running.fund_payments(5_000 * USDC_SCALE)
        yield running


@pytest.fixture
def circle(chain):
    api = FakeCircleApi(chain, FakeCircleState()).start()
    yield api
    api.stop()


def _provider(kind: str, chain, circle, guard: str | None = None):
    guard = guard or chain.guard_address
    if kind == "local":
        settings = Settings(
            _env_file=None,
            payment_provider="local",
            local_payment_private_key=chain.wallet.key.hex(),
            local_payment_guard_address=guard,
            local_payment_rpc_url=chain.url,
            permit_signing_private_key=DEFAULT_POLICY_KEY,
        )
        return LocalKeyPaymentProvider(settings, SIGNER)
    settings = Settings(
        _env_file=None,
        payment_provider="circle",
        circle_api_key="fake-circle-key",
        circle_entity_secret=DEFAULT_ENTITY_SECRET,
        circle_wallet_id=circle.state.wallet_id,
        circle_wallet_address=chain.wallet.address,
        circle_guard_address=guard,
        circle_rpc_url=chain.url,
        circle_api_base_url=circle.base_url,
        permit_signing_private_key=DEFAULT_POLICY_KEY,
    )
    return CircleDeveloperControlledWalletProvider(settings, SIGNER)


def _payment(chain, number: int, *, recipient: str = SUPPLIER, units: int = USDC_SCALE, guard: str | None = None):
    import uuid

    permit = PaymentPermit(
        payer=chain.wallet.address,
        token=ARC_TESTNET_USDC,
        recipient=recipient,
        amount_units=units,
        evidence_hash="0x" + "ab" * 32,
        payment_id="0x" + f"{number:064x}",
        expiry=int(time.time()) + 600,
        chain_id=ARC_TESTNET_CHAIN_ID,
        guard_address=guard or chain.guard_address,
    )
    return {
        "payment_id": permit.payment_id,
        "permit": permit.to_dict(),
        "signature": SIGNER.sign(permit),
        "payment_idempotency_key": str(uuid.uuid4()),
    }


def _another_contract(chain, treasurer: str | None = None) -> str:
    from arc_payables.fake_circle import load_artifact

    limits = (1_000 * USDC_SCALE, 10_000 * USDC_SCALE, 5_000 * USDC_SCALE, 86_400)
    roles = (chain.token_address, SIGNER.address, chain.pauser.address, treasurer or chain.treasurer.address)
    return chain.deploy(load_artifact("PaymentVault"), *roles, *limits)


KINDS = pytest.mark.parametrize("kind", ["local", "circle"])
KIND_NUMBER = {"local": 0, "circle": 1}


@KINDS
def test_the_money_is_read_from_the_contract_and_paid_from_there(chain, circle, kind):
    provider = _provider(kind, chain, circle)
    held, received = chain.erc20_balance(chain.guard_address), chain.erc20_balance(SUPPLIER)
    assert provider.get_balance().balance_units == held
    assert chain.erc20_balance(chain.wallet.address) == 0
    result = provider.submit_authorized(_payment(chain, 1 if kind == "local" else 2))
    assert result.status == PaymentStatus.CONFIRMED
    assert chain.erc20_balance(SUPPLIER) - received == USDC_SCALE
    assert held - provider.get_balance().balance_units == USDC_SCALE


@KINDS
def test_a_payment_of_the_contract_used_before_is_still_found(chain, circle, kind):
    """The answer "not found" would let the bill be paid a second time from the new contract."""
    payment = _payment(chain, 3 if kind == "local" else 4)
    assert _provider(kind, chain, circle).submit_authorized(payment).status == PaymentStatus.CONFIRMED
    # The process died before it could save the transaction, and then the contract was changed.
    after = _provider(kind, chain, circle, guard=_another_contract(chain)).inspect_payment(payment)
    assert after.status in {PaymentStatus.CONFIRMED, PaymentStatus.UNCERTAIN}

    unpaid = _payment(chain, 5 if kind == "local" else 6)
    after = _provider(kind, chain, circle, guard=_another_contract(chain)).inspect_payment(unpaid)
    assert after.status == PaymentStatus.NOT_FOUND


@KINDS
def test_a_permit_for_the_contract_used_before_is_not_sent(chain, circle, kind):
    provider = _provider(kind, chain, circle, guard=_another_contract(chain))
    with pytest.raises((LocalPaymentError, CircleAdapterError), match="permit") as refused:
        provider.submit_authorized(_payment(chain, 7))
    assert not refused.value.uncertain
    assert not chain.guard_used(_payment(chain, 7)["payment_id"])


@KINDS
def test_a_contract_that_does_not_hold_the_money_is_refused(chain, circle, kind):
    # Answers policySigner() and paymentToken() like the first contract did, and reverts for everything else.
    code = "5f3560e01c"
    for signature, answer in (("policySigner()", SIGNER.address), ("paymentToken()", chain.token_address)):
        # Not this function: jump over the answer, which is one word with the address in it.
        after = len(code) // 2 + 38
        code += f"8063{selector(signature).hex()}1415{'60'}{after:02x}57" + f"73{answer[2:].lower()}5f5260205ff35b"
    old = "0x" + "0c" * 20
    chain.set_code(old, "0x" + code + "5f5ffd")
    provider = _provider(kind, chain, circle, guard=old)
    with pytest.raises((LocalPaymentError, CircleAdapterError), match="old kind") as refused:
        provider.get_balance()
    assert not refused.value.uncertain


@KINDS
def test_the_paying_wallet_must_not_be_the_treasurer(chain, circle, kind):
    provider = _provider(kind, chain, circle, guard=_another_contract(chain, treasurer=chain.wallet.address))
    with pytest.raises((LocalPaymentError, CircleAdapterError), match="another treasurer"):
        provider.submit_authorized(_payment(chain, 8))


@KINDS
def test_the_paying_wallet_must_not_be_the_signing_key(chain, circle, kind, monkeypatch):
    provider = _provider(kind, chain, circle)
    wallet = EIP712PermitSigner(chain.wallet.key)
    from arc_payables.fake_circle import load_artifact

    limits = (1_000 * USDC_SCALE, 10_000 * USDC_SCALE, 5_000 * USDC_SCALE, 86_400)
    roles = (chain.token_address, wallet.address, chain.pauser.address, chain.treasurer.address)
    provider.signer, provider.guard_address = wallet, chain.deploy(load_artifact("PaymentVault"), *roles, *limits)
    with pytest.raises((LocalPaymentError, CircleAdapterError), match="also the key that signs permits") as refused:
        provider.get_balance()
    assert contract_problem(refused.value)


@KINDS
def test_a_node_that_fails_is_not_taken_for_an_old_contract(chain, circle, kind, monkeypatch):
    provider = _provider(kind, chain, circle)
    client = provider._client if kind == "local" else provider.rpc
    post, asked = client.post, "0x" + selector("treasurer()").hex()

    def busy(url, json):
        if asked in str(json["params"]):
            return httpx.Response(200, json={"error": {"message": "rate limited"}}, request=httpx.Request("POST", url))
        return post(url, json=json)

    monkeypatch.setattr(client, "post", busy)
    with pytest.raises((LocalPaymentError, CircleAdapterError)) as failed:
        provider.get_balance()
    assert "old kind" not in str(failed.value)
    monkeypatch.setattr(client, "post", post)
    assert provider.get_balance().balance_units > 0, "one failure must not be remembered"


@KINDS
def test_the_limits_and_the_pause_are_read_from_the_contract(chain, circle, kind):
    provider = _provider(kind, chain, circle)
    limits = {
        "per_payment_cap": 1_000 * USDC_SCALE,
        "epoch_cap": 10_000 * USDC_SCALE,
        "recipient_epoch_cap": 5_000 * USDC_SCALE,
    }
    read = provider.guard_limits()
    assert {key: read[key] for key in limits} == limits
    assert (read["epoch_length"] > 0, read["paused"], provider.contract_paused()) == (True, 0, False)
    before = provider.guard_epoch_spent()
    assert provider.submit_authorized(_payment(chain, 60 + KIND_NUMBER[kind])).status == PaymentStatus.CONFIRMED
    assert provider.guard_epoch_spent() - before == USDC_SCALE

    chain.set_guard_paused(True)
    try:
        assert (provider.guard_limits()["paused"], provider.contract_paused()) == (1, True)
        assert provider.contract_refusal(SUPPLIER, 1) == "GUARD_PAUSED"
        operations = len(circle.state.transactions)
        payment = _payment(chain, 62 + KIND_NUMBER[kind])
        refused = provider.submit_authorized(payment)
        assert (refused.status, refused.failure_code) == (PaymentStatus.FAILED, "GUARD_PAUSED")
        assert len(circle.state.transactions) == operations, "nothing may be sent to Circle"
        assert not chain.guard_used(payment["payment_id"])
    finally:
        chain.set_guard_paused(False)
    assert provider.contract_refusal(SUPPLIER, 1) is None


@KINDS
def test_an_amount_is_refused_for_the_limit_it_breaks(chain, circle, kind):
    from arc_payables.fake_circle import load_artifact

    # The contract allows a limit per supplier below the one per payment.
    limits = (100 * USDC_SCALE, 100 * USDC_SCALE, 60 * USDC_SCALE, 10**10)
    roles = (chain.token_address, SIGNER.address, chain.pauser.address, chain.treasurer.address)
    guard = chain.deploy(load_artifact("PaymentVault"), *roles, *limits)
    provider = _provider(kind, chain, circle, guard=guard)
    assert provider.contract_refusal(SUPPLIER, 60 * USDC_SCALE) is None
    assert provider.contract_refusal(SUPPLIER, 60 * USDC_SCALE + 1) == "GUARD_PER_PAYMENT_CAP_EXCEEDED"
    asked = []
    provider.remaining_budget = lambda recipient: asked.append(recipient) or 50 * USDC_SCALE
    assert provider.contract_refusal(SUPPLIER, 50 * USDC_SCALE) is None
    assert provider.contract_refusal(SUPPLIER, 50 * USDC_SCALE + 1) == "GUARD_EPOCH_BUDGET_EXCEEDED"
    asked.clear()
    seen: dict = {}
    answers = [provider.contract_refusal(SUPPLIER, units * USDC_SCALE, seen) for units in (50, 51, 40)]
    assert (answers, len(asked)) == ([None, "GUARD_EPOCH_BUDGET_EXCEEDED", None], 1), "a plan asks once per supplier"


@KINDS
def test_an_address_without_a_contract_reads_as_unknown(chain, circle, kind):
    """The node answers such a question with nothing. That is no limit of zero, and no reason for a server error."""
    provider = _provider(kind, chain, circle, guard="0x" + "0e" * 20)
    assert provider.guard_limits() is None
    assert provider.guard_epoch_spent() is None
    assert provider.remaining_budget(SUPPLIER) is None
    assert provider.contract_refusal(SUPPLIER, USDC_SCALE) is None
    assert provider.contract_paused() is False


def test_the_wallet_key_alone_moves_nothing(chain):
    """Everything a thief with the wallet's key could send, sent for real."""
    held = chain.erc20_balance(chain.guard_address)
    payment = _payment(chain, 9, recipient=THIEF)
    forged = EIP712PermitSigner(chain.wallet.key).sign(PaymentPermit(**payment["permit"]))
    amount = _word(hex(USDC_SCALE))
    attempts = [
        (chain.guard_address, encode_permit_call(PaymentPermit(**payment["permit"]), forged)),
        (chain.guard_address, "0x" + selector("withdraw(uint256)").hex() + amount),
        (chain.guard_address, "0x" + selector("unpause()").hex()),
        (
            chain.token_address,
            "0x"
            + selector("transferFrom(address,address,uint256)").hex()
            + _word(chain.guard_address)
            + _word(THIEF)
            + amount,
        ),
        (chain.token_address, "0x" + selector("transfer(address,uint256)").hex() + _word(THIEF) + amount),
    ]
    for to, data in attempts:
        sent = chain.send(to=to, data=data, private_key=chain.wallet.key)
        assert int(chain.wait_receipt(sent)["status"], 16) == 0, data[:10]
    assert chain.erc20_balance(THIEF) == 0
    assert chain.erc20_balance(chain.guard_address) == held


def test_with_the_signing_key_too_a_thief_gets_one_daily_budget(tmp_path):
    """The app's own checks are gone here. Only the contract's limits are left."""
    with AnvilChain() as robbed:
        caps = {"per_payment_cap": 100 * USDC_SCALE, "epoch_cap": 300 * USDC_SCALE}
        # One period that never ends, so the budget cannot start again in the middle of the test.
        robbed.deploy_suite(SIGNER.address, recipient_epoch_cap=300 * USDC_SCALE, epoch_length=2**40, **caps)
        robbed.fund_native(robbed.wallet.address, 10**18)
        robbed.fund_payments(5_000 * USDC_SCALE)
        stolen = []
        for number in range(1, 8):
            to = Account.from_key("0x" + f"{number:064x}").address
            payment = _payment(robbed, number, recipient=to, units=100 * USDC_SCALE)
            call = encode_permit_call(PaymentPermit(**payment["permit"]), payment["signature"])
            sent = robbed.send(to=robbed.guard_address, data=call, private_key=robbed.wallet.key)
            stolen.append(int(robbed.wait_receipt(sent)["status"], 16))
        assert stolen == [1, 1, 1, 0, 0, 0, 0]
        assert robbed.erc20_balance(robbed.guard_address) == 4_700 * USDC_SCALE


def test_circle_may_pay_the_gas_of_an_empty_wallet(chain, circle, monkeypatch):
    execute, received = circle.execute, chain.erc20_balance(SUPPLIER)

    def sponsored(body):
        chain.fund_native(chain.wallet.address, 10**18)
        return execute(body)

    def refused(body):
        raise FakeExecutorError("Not enough funds to fulfill the withdraw request.")

    chain.fund_native(chain.wallet.address, 0)
    try:
        monkeypatch.setattr(circle, "execute", refused)
        with pytest.raises(CircleAdapterError) as failed:
            _provider("circle", chain, circle).submit_authorized(_payment(chain, 20))
        assert failed.value.uncertain is False and chain.erc20_balance(SUPPLIER) == received
        monkeypatch.setattr(circle, "execute", sponsored)
        paid = _provider("circle", chain, circle).submit_authorized(_payment(chain, 21))
        assert paid.status == PaymentStatus.CONFIRMED and chain.erc20_balance(SUPPLIER) - received == USDC_SCALE
        chain.fund_native(chain.wallet.address, 0)
        own = _provider("local", chain, circle).submit_authorized(_payment(chain, 22))
        assert own.failure_code == "INSUFFICIENT_ARC_NATIVE_USDC_FOR_GAS", "nobody pays for a local key"
    finally:
        chain.fund_native(chain.wallet.address, 10**18)


def test_an_empty_circle_wallet_is_a_note_and_no_alert(runtime, monkeypatch):
    workflow, provider = runtime["workflow"], runtime["payment"]
    monkeypatch.setattr(provider, "native_gas_balance", lambda: 0, raising=False)
    monkeypatch.setattr(provider, "gas_may_be_sponsored", True, raising=False)
    snapshot = collect(workflow)
    alerts = evaluate_alerts(outcome="ok", consecutive_failures=0, snapshot=snapshot, settings=workflow.settings)
    assert "wallet_gas_low" not in {alert.code for alert in alerts}
    item = next(item for item in build_attention(workflow)["items"] if item["code"] == "wallet_gas_low")
    assert item["severity"] == "info" and "as long as Circle pays" in item["summary"]
    assert CircleDeveloperControlledWalletProvider.gas_may_be_sponsored is True
    assert not hasattr(LocalKeyPaymentProvider, "gas_may_be_sponsored")


def test_someone_is_told_when_the_wallet_runs_out_of_gas(runtime, monkeypatch):
    workflow, provider = runtime["workflow"], runtime["payment"]

    def codes():
        snapshot = collect(workflow)
        alerts = evaluate_alerts(outcome="ok", consecutive_failures=0, snapshot=snapshot, settings=workflow.settings)
        shown = {item["code"] for item in build_attention(workflow)["items"]}
        return {"wallet_gas_low"} & {alert.code for alert in alerts}, {"wallet_gas_low"} & shown, render(snapshot)

    told, shown, metrics = codes()
    assert not told and not shown and "arc_payables_wallet_gas_usdc" not in metrics, "simulated payments need no gas"
    monkeypatch.setattr(provider, "native_gas_balance", lambda: 10**17, raising=False)
    told, shown, metrics = codes()
    assert not told and not shown and "arc_payables_wallet_gas_usdc 0.1" in metrics
    monkeypatch.setattr(provider, "native_gas_balance", lambda: 10**17 - 10**12, raising=False)
    told, shown, _ = codes()
    assert told and shown

    def unreadable():
        raise RuntimeError("node is away")

    monkeypatch.setattr(provider, "native_gas_balance", unreadable, raising=False)
    told, shown, _ = codes()
    assert not told and not shown


def test_the_answer_of_the_test_node_is_a_revert(chain):
    """The check for old contracts goes by this word, so a change in the node's wording has to be noticed."""
    data = "0x" + selector("noSuchFunction()").hex()
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "eth_call",
        "params": [{"to": chain.guard_address, "data": data}, "latest"],
    }
    assert "revert" in json.dumps(httpx.post(chain.url, json=body).json()["error"]).lower()


@pytest.mark.parametrize(
    ("raised", "shown"),
    [
        (CircleAdapterError(OLD_CONTRACT), "old kind"),
        (LocalPaymentError(TREASURER_IS_THE_WALLET), "another treasurer"),
        (LocalPaymentError("no answer from https://node.example/v2/secret-token"), "Try again"),
    ],
)
def test_the_console_says_why_nothing_can_be_paid(tmp_path, monkeypatch, raised, shown):
    """After an update the old contract is still configured. The first page must open and name the reason."""

    def refused(self):
        raise raised

    monkeypatch.setattr(MockPaymentProvider, "get_balance", refused)
    settings = Settings(_env_file=None, database_path=tmp_path / "console.sqlite3")
    with TestClient(create_app(settings=settings), raise_server_exceptions=False) as client:
        assert client.post("/demo/start").status_code == 200
        for path in ("/forecast", "/plan"):
            answer = client.get(path)
            assert answer.status_code == 503, path
            assert answer.json()["error"]["code"] == "payment_provider_unavailable"
            assert shown in answer.json()["error"]["message"] and "secret-token" not in answer.text
        checked = client.post("/invoices/demo-invoice-legitimate/evaluate")
        assert checked.status_code == 503 and "secret-token" not in checked.text
        attention = client.get("/attention").json()
    assert attention["treasury_usdc"] is None, "an unknown balance is not a balance of 0"
    items = {item["code"]: item for item in attention["items"]}
    if shown == "Try again":
        assert "treasury_unreadable" in items and "wrong_contract" not in items
    else:
        reason = str(raised).split(". ")[0]
        assert items["wrong_contract"]["severity"] == "critical"
        assert items["wrong_contract"]["summary"] == f"Nothing can be paid: {reason}."
        assert "treasury_unreadable" not in items


def test_the_test_chain_takes_another_port_when_its_own_is_taken(monkeypatch):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        busy, choose = taken.getsockname()[1], fake_circle._free_port
        ports = [busy, busy]
        monkeypatch.setattr(fake_circle, "_free_port", lambda: ports.pop() if ports else choose())
        with AnvilChain() as running:
            assert running.port != busy and int(running.rpc("eth_chainId", []), 16) == ARC_TESTNET_CHAIN_ID
        with pytest.raises(FakeExecutorError, match="already in use"):
            AnvilChain(port=busy).start()
