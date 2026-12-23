"""What the local-key executor refuses on its own, against scripted node answers.

test_local_payment.py runs the real contract. Here every answer is chosen, so each refusal is seen alone
and a request the executor should never have made fails the test.
"""

from __future__ import annotations

import json
from dataclasses import replace

import httpx
import pytest

from arc_payables import local_payment
from arc_payables.domain import ARC_TESTNET_CHAIN_ID, ARC_TESTNET_USDC, PaymentPermit
from arc_payables.local_payment import ERROR_BY_SELECTOR, LocalKeyPaymentProvider, LocalPaymentError
from arc_payables.security import EIP712PermitSigner
from arc_payables.settings import Settings

PAYER_KEY = "0x" + "11" * 32
GUARD = "0x" + "22" * 20
SUPPLIER = "0x" + "33" * 20
OTHER = "0x" + "44" * 20
AMOUNT = 250_000_000
EXPIRY = 2_000_000_000


def _provider(answers: dict | None = None, *, status: int = 200, **overrides) -> LocalKeyPaymentProvider:
    """A provider whose node knows only `answers`, by RPC method. An exception type is a JSON-RPC error."""
    settings = Settings(
        **{
            "_env_file": None,
            "payment_provider": "local",
            "local_payment_private_key": PAYER_KEY,
            "local_payment_guard_address": GUARD,
            "local_payment_rpc_url": "https://rpc.invalid",
            **overrides,
        }
    )
    provider = LocalKeyPaymentProvider(settings, EIP712PermitSigner("0x" + "55" * 32))

    def respond(request: httpx.Request) -> httpx.Response:
        method = json.loads(request.content)["method"]
        assert answers and method in answers, f"the executor must not ask for {method} here"
        body = answers[method]
        return httpx.Response(status, json=body if isinstance(body, dict) and "error" in body else {"result": body})

    provider._client = httpx.Client(transport=httpx.MockTransport(respond))
    return provider


def _permit(provider: LocalKeyPaymentProvider, **changes) -> PaymentPermit:
    permit = PaymentPermit(
        payer=provider.payer_address,
        token=ARC_TESTNET_USDC,
        recipient=SUPPLIER,
        amount_units=AMOUNT,
        evidence_hash="0x" + "ab" * 32,
        payment_id="0x" + "cd" * 32,
        expiry=EXPIRY,
        chain_id=ARC_TESTNET_CHAIN_ID,
        guard_address=GUARD,
    )
    return replace(permit, **changes)


def _payment(provider: LocalKeyPaymentProvider, **changes) -> dict:
    permit = _permit(provider, **changes)
    return {"payment_id": permit.payment_id, "permit": permit.to_dict(), "signature": provider.signer.sign(permit)}


# Configuration


def test_a_missing_or_different_key_is_refused_at_the_start():
    with pytest.raises(LocalPaymentError, match="LOCAL_PAYMENT_PRIVATE_KEY is required"):
        _provider(local_payment_private_key=None)
    with pytest.raises(LocalPaymentError, match="LOCAL_PAYMENT_ADDRESS does not match"):
        _provider(local_payment_address=OTHER)


def test_an_address_without_a_contract_is_not_a_guard():
    for code in ("0x", "", None):
        provider = _provider({"eth_chainId": hex(ARC_TESTNET_CHAIN_ID), "eth_getCode": code})
        with pytest.raises(LocalPaymentError, match="no contract code"):
            provider.assert_arc_network()


# Node answers


@pytest.mark.parametrize("status", [400, 429, 500])
def test_an_http_error_is_never_read_as_an_answer(status):
    with pytest.raises(LocalPaymentError, match=f"HTTP {status}"):
        _provider({"eth_getBalance": "0x1"}, status=status).native_gas_balance()


def test_a_json_rpc_error_is_never_read_as_an_answer():
    provider = _provider({"eth_getBalance": {"error": {"message": "node is syncing"}, "result": "0x1"}})
    with pytest.raises(LocalPaymentError, match="node is syncing"):
        provider.native_gas_balance()


def test_a_contract_read_without_data_is_refused():
    with pytest.raises(LocalPaymentError, match="eth_call returned no data"):
        _provider({"eth_call": None})._read_uint("perPaymentCap()")


# The permit against this executor


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"payer": OTHER}, "payer"),
        ({"token": OTHER}, "token"),
        ({"guard_address": OTHER}, "guard address"),
        ({"chain_id": 1}, "chain id"),
    ],
    ids=["payer", "token", "contract", "chain"],
)
def test_a_permit_for_another_payer_token_contract_or_chain_is_refused_unsent(changes, says):
    provider = _provider()
    provider._chain_verified = True
    with pytest.raises(LocalPaymentError, match=says):
        provider.submit_authorized(_payment(provider, **changes))


def test_a_payment_without_a_signature_is_refused_unsent():
    provider = _provider()
    provider._chain_verified = True
    with pytest.raises(LocalPaymentError, match="missing the policy signature"):
        provider.submit_authorized({**_payment(provider), "signature": ""})


# Limits, exactly at the limit and one unit past it


@pytest.mark.parametrize(
    ("balance", "gas", "code"),
    [
        (AMOUNT, 1, "REACHED_THE_CONTRACT_CHECKS"),
        (AMOUNT - 1, 1, "INSUFFICIENT_USDC_BALANCE"),
        (AMOUNT, 0, "INSUFFICIENT_ARC_NATIVE_USDC_FOR_GAS"),
    ],
)
def test_the_whole_balance_can_be_paid_but_not_without_gas(monkeypatch, balance, gas, code):
    provider = _provider({"eth_getBalance": hex(gas), "eth_call": f"0x{balance:064x}"})
    provider._chain_verified = True
    monkeypatch.setattr(provider, "_guard_used", lambda _payment_id: False)
    monkeypatch.setattr(provider, "guard_precondition_failure", lambda _permit: "REACHED_THE_CONTRACT_CHECKS")
    assert provider.submit_authorized(_payment(provider)).failure_code == code


@pytest.mark.parametrize(
    ("block_time", "cap", "remaining", "code"),
    [
        (EXPIRY - 1, AMOUNT, AMOUNT, None),
        (EXPIRY, AMOUNT, AMOUNT, "PERMIT_EXPIRED"),
        (EXPIRY - 1, AMOUNT - 1, AMOUNT, "GUARD_PER_PAYMENT_CAP_EXCEEDED"),
        (EXPIRY - 1, 0, AMOUNT, None),
        (EXPIRY - 1, AMOUNT, AMOUNT - 1, "GUARD_EPOCH_BUDGET_EXCEEDED"),
    ],
    ids=["at every limit", "at the expiry", "above the cap", "cap switched off", "above the budget"],
)
def test_the_contract_limits_are_read_the_way_the_contract_applies_them(monkeypatch, block_time, cap, remaining, code):
    provider = _provider({"eth_getBlockByNumber": {"timestamp": hex(block_time)}})
    addresses = {"policySigner()": provider.signer.address, "paymentToken()": ARC_TESTNET_USDC}
    monkeypatch.setattr(provider, "_guard_paused", lambda: False)
    monkeypatch.setattr(provider, "_guard_used", lambda _payment_id: False)
    monkeypatch.setattr(provider, "_read_address", addresses.__getitem__)
    monkeypatch.setattr(provider, "_read_uint", lambda _signature: cap)
    monkeypatch.setattr(provider, "remaining_budget", lambda _recipient: remaining)
    assert provider.guard_precondition_failure(_permit(provider)) == code


# Sending


def test_a_contract_error_without_arguments_is_named():
    """Such an error is the four selector bytes alone, the shortest data a named refusal can have."""
    for selector, code in ERROR_BY_SELECTOR.items():
        answer = {"error": {"message": "execution reverted", "data": "0x" + selector}}
        assert _provider({"eth_call": answer})._simulate("0x") == code


def test_a_chain_without_a_base_fee_uses_its_gas_price():
    provider = _provider({"eth_getBlockByNumber": {"baseFeePerGas": "0x0"}, "eth_gasPrice": "0x7"})
    assert provider._fee_fields() == {"gasPrice": 7}


def test_waiting_for_a_receipt_ends_at_the_deadline(monkeypatch):
    provider = _provider(local_payment_receipt_timeout_seconds=30)
    clock = iter([100.0, 130.0])
    monkeypatch.setattr(local_payment.time, "monotonic", lambda: next(clock))
    assert provider._wait_receipt("0x" + "ef" * 32) is None


# The emergency stop


def test_the_emergency_stop_needs_its_own_key():
    with pytest.raises(RuntimeError, match="PAYMENT_GUARD_PAUSER_KEY is not configured"):
        _provider().set_guard_paused(True)


@pytest.mark.parametrize("receipt", [{"status": "0x0"}, None], ids=["reverted", "not seen"])
def test_a_stop_that_did_not_happen_is_not_reported_as_done(monkeypatch, receipt):
    provider = _provider(
        {
            "eth_getTransactionCount": "0x0",
            "eth_getBlockByNumber": {"baseFeePerGas": "0x1"},
            "eth_sendRawTransaction": "0x" + "ef" * 32,
        },
        payment_guard_pauser_key="0x" + "66" * 32,
    )
    monkeypatch.setattr(provider, "_wait_receipt", lambda _hash: receipt)
    with pytest.raises(RuntimeError, match="reverted or was not observed"):
        provider.set_guard_paused(True)
