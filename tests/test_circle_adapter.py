from __future__ import annotations

import base64
import json
import uuid
from dataclasses import replace

import httpx
import pytest
from Crypto.Cipher import PKCS1_OAEP
from Crypto.Hash import SHA256
from Crypto.PublicKey import RSA

from arc_payables.circle_adapter import (
    CircleAdapterError,
    CircleDeveloperControlledWalletProvider,
    CircleNotificationKeys,
    CircleNotificationKeyUnavailable,
)
from arc_payables.crypto_utils import encrypt_circle_entity_secret
from arc_payables.domain import ARC_TESTNET_CHAIN_ID, ARC_TESTNET_USDC, PaymentPermit
from arc_payables.security import EIP712PermitSigner
from arc_payables.settings import Settings


def _provider(rpc_handler=None, api_handler=None, api_key="test-api-key"):
    settings = Settings(
        _env_file=None,
        payment_provider="circle",
        circle_api_key=api_key,
        circle_entity_secret="11" * 32,
        circle_wallet_id="test-wallet-id",
        circle_wallet_address="0x1111111111111111111111111111111111111111",
        circle_guard_address="0x2222222222222222222222222222222222222222",
        permit_signing_private_key="0x" + "01".zfill(64),
    )
    rpc_client = httpx.Client(
        transport=httpx.MockTransport(rpc_handler or (lambda request: httpx.Response(200, json={"result": "0x4d12b2"})))
    )
    api_client = httpx.Client(
        transport=httpx.MockTransport(api_handler or (lambda request: httpx.Response(200, json={"data": {}})))
    )
    signer = EIP712PermitSigner(settings.permit_signing_private_key)
    return CircleDeveloperControlledWalletProvider(settings, signer, client=api_client, rpc_client=rpc_client)


def test_entity_secret_encryption_uses_rsa_oaep_sha256():
    rsa_key = RSA.generate(2048)
    secret = bytes.fromhex("ab" * 32)
    ciphertext = encrypt_circle_entity_secret(secret.hex(), rsa_key.publickey().export_key().decode())
    encrypted_bytes = base64.b64decode(ciphertext)
    cipher = PKCS1_OAEP.new(rsa_key, hashAlgo=SHA256)
    assert cipher.decrypt(encrypted_bytes) == secret


def test_circle_refuses_any_chain_other_than_arc_testnet():
    def wrong_chain(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/"
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "0x1"})

    provider = _provider(rpc_handler=wrong_chain)
    with pytest.raises(CircleAdapterError, match="not Arc Testnet"):
        provider.get_balance()


def test_circle_status_requires_complete_and_reads_the_reported_fee():
    responses = [
        httpx.Response(
            200, json={"data": {"transaction": {"state": "CONFIRMED", "txHash": "0xabc", "networkFee": "0.01"}}}
        ),
        httpx.Response(
            200, json={"data": {"transaction": {"state": "COMPLETE", "txHash": "0xdef", "networkFee": "0.01"}}}
        ),
        httpx.Response(
            200,
            json={
                "data": {
                    "transaction": {
                        "state": "COMPLETE",
                        "txHash": "0x123",
                        "networkFeeUsdc": {"currency": "USDC", "decimals": 6, "amount": "0.01"},
                    }
                }
            },
        ),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    provider = _provider(api_handler=handler)
    pending = provider._circle_status("tx-1")
    assert pending.status.value == "PENDING"
    # Circle documents CONFIRMED as intermediate; a fee it reported is still a real reading.
    assert pending.fee_units == 10_000
    complete_scalar = provider._circle_status("tx-2")
    assert complete_scalar.status.value == "CONFIRMED"
    assert complete_scalar.fee_units == 10_000
    complete_explicit = provider._circle_status("tx-3")
    assert complete_explicit.fee_units == 10_000


def test_circle_reads_the_live_scalar_fee_at_native_precision():
    """The live Arc Testnet shape: a scalar with 18 decimals, which 6-decimal units cannot produce.

    These are the two real fees from one Circle settlement: the exact-allowance approval and the
    guard call that followed it. Refusing this scalar left the settlement unbookable, so the
    ledger writeback disabled itself with NETWORK_FEE_UNAVAILABLE.
    """
    assert CircleDeveloperControlledWalletProvider._fee_units({"networkFee": "0.012782809774011913"}) == 12_783
    assert (
        CircleDeveloperControlledWalletProvider._fee_units(
            {"networkFeeUsdc": {"currency": "USDC", "decimals": 18, "amount": "0.016327586196192114"}}
        )
        == 16_328
    )


def test_circle_never_invents_a_fee_it_cannot_read():
    for payload in (
        {},
        {"networkFee": None},
        {"networkFee": "abc"},
        {"networkFee": "-0.01"},
        {"networkFeeUsdc": {"currency": "EUR", "decimals": 6, "amount": "1"}},
        {"networkFeeUsdc": {"currency": "USDC", "decimals": 7, "amount": "1"}},
        # A 6-decimal amount the token scale cannot express exactly is not a bookable fee.
        {"networkFeeUsdc": {"currency": "USDC", "decimals": 6, "amount": "0.0000001"}},
    ):
        assert CircleDeveloperControlledWalletProvider._fee_units(payload) is None


def test_circle_post_5xx_is_uncertain_but_read_failure_is_not_a_submission():
    def unavailable(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "unavailable"})

    provider = _provider(api_handler=unavailable)
    with pytest.raises(CircleAdapterError) as post_error:
        provider._api_request("POST", "/developer/transactions/contractExecution", json_body={})
    assert post_error.value.uncertain
    with pytest.raises(CircleAdapterError) as get_error:
        provider._api_request("GET", "/wallets/test-wallet-id")
    assert not get_error.value.uncertain


def test_an_incomplete_configuration_is_refused_at_the_start():
    with pytest.raises(CircleAdapterError, match="configuration is incomplete"):
        _provider(api_key=None)


@pytest.mark.parametrize("address", ["0x" + "1" * 39, "11" * 21, "0x" + "g" * 40])
def test_a_malformed_wallet_or_guard_address_is_refused(address):
    with pytest.raises(CircleAdapterError, match="address is invalid"):
        CircleDeveloperControlledWalletProvider._checksum(address)


def _verified_provider():
    """A provider past its wallet and contract checks. Any request after the chain id fails the test."""

    def only_the_chain_id(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["method"] == "eth_chainId", "nothing may be read or sent for this payment"
        return httpx.Response(200, json={"result": hex(ARC_TESTNET_CHAIN_ID)})

    def nothing(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Circle must not be asked to do anything")

    provider = _provider(rpc_handler=only_the_chain_id, api_handler=nothing)
    provider._wallet_verified = provider._guard_verified = True
    return provider


def _payment(provider, *, key: str | None = None, **changes) -> dict:
    permit = PaymentPermit(
        payer=provider.wallet_address,
        token=ARC_TESTNET_USDC,
        recipient="0x" + "33" * 20,
        amount_units=250_000_000,
        evidence_hash="0x" + "ab" * 32,
        payment_id="0x" + "cd" * 32,
        expiry=2_000_000_000,
        chain_id=ARC_TESTNET_CHAIN_ID,
        guard_address=provider.guard_address,
    )
    permit = replace(permit, **changes)
    return {
        "payment_id": permit.payment_id,
        "permit": permit.to_dict(),
        "signature": provider.signer.sign(permit),
        "payment_idempotency_key": key or str(uuid.uuid4()),
    }


def test_a_permit_changed_after_signing_is_refused_unsent():
    provider = _verified_provider()
    payment = _payment(provider)
    payment["permit"]["recipient"] = "0x" + "44" * 20
    with pytest.raises(CircleAdapterError, match="signature is invalid"):
        provider.submit_authorized(payment)


@pytest.mark.parametrize(
    "changes",
    [{"payer": "0x" + "44" * 20}, {"token": "0x" + "44" * 20}, {"guard_address": "0x" + "44" * 20}, {"chain_id": 1}],
    ids=["payer", "token", "contract", "chain"],
)
def test_a_signed_permit_for_another_payer_token_contract_or_chain_is_refused_unsent(changes):
    provider = _verified_provider()
    with pytest.raises(CircleAdapterError, match="does not match the configured"):
        provider.submit_authorized(_payment(provider, **changes))


def test_an_idempotency_key_circle_would_not_accept_is_refused_unsent():
    provider = _verified_provider()
    with pytest.raises(CircleAdapterError, match="UUID v4"):
        provider.submit_authorized(_payment(provider, key=str(uuid.uuid1())))


def _circle(create, public_key=None):
    """Circle's API answering a contract call with `create`."""
    rsa_key = RSA.generate(2048).publickey().export_key().decode()

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"data": {"publicKey": rsa_key if public_key is None else public_key}})
        return create

    return _provider(api_handler=respond)


def _execute(provider):
    return provider._create_contract_execution("0x" + "22" * 20, "0x", str(uuid.uuid4()), "0x" + "cd" * 32)


def test_a_submission_circle_does_not_name_is_uncertain_not_failed():
    with pytest.raises(CircleAdapterError, match="omitted transaction ID") as error:
        _execute(_circle(httpx.Response(200, json={"data": {}})))
    assert error.value.uncertain


def test_a_refused_submission_is_a_certain_failure():
    with pytest.raises(CircleAdapterError, match="HTTP 400") as error:
        _execute(_circle(httpx.Response(400, json={"data": {"id": "looks-like-a-transaction"}})))
    assert not error.value.uncertain


def test_an_answer_that_is_not_an_object_is_uncertain():
    with pytest.raises(CircleAdapterError, match="invalid response") as error:
        _execute(_circle(httpx.Response(200, json=["not", "an", "object"])))
    assert error.value.uncertain


def test_nothing_is_submitted_without_circles_encryption_key():
    with pytest.raises(CircleAdapterError, match="public key response is invalid"):
        _execute(_circle(httpx.Response(200, json={"data": {"id": "sent"}}), public_key=""))


def test_a_node_error_or_a_reply_without_data_is_never_read_as_an_answer():
    def error_beside_a_result(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": {"message": "syncing"}, "result": "0x1"})

    with pytest.raises(CircleAdapterError, match="eth_call failed"):
        _provider(rpc_handler=error_beside_a_result)._guard_used("0x" + "ab" * 32)
    for result in (None, "not hex", 7):
        provider = _provider(rpc_handler=lambda request, result=result: httpx.Response(200, json={"result": result}))
        with pytest.raises(CircleAdapterError, match="invalid eth_call result"):
            provider._guard_used("0x" + "ab" * 32)


@pytest.mark.parametrize(
    ("response", "says"),
    [
        (httpx.Response(400, json={"data": {"publicKey": "a-key"}}), "refused"),
        (httpx.Response(200, json={"data": {}}), "held no key"),
    ],
    ids=["refused", "no key"],
)
def test_a_notification_key_that_was_not_delivered_is_unavailable(response, says):
    client = httpx.Client(transport=httpx.MockTransport(lambda request: response))
    keys = CircleNotificationKeys("https://circle.invalid", None, client=client)
    with pytest.raises(CircleNotificationKeyUnavailable, match=says):
        keys.public_key("key-1")
