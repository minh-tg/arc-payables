from __future__ import annotations

import time
from dataclasses import asdict
from types import SimpleNamespace

import pytest
from eth_account import Account

from arc_payables.domain import PaymentPermit
from arc_payables.dossier import _recovered_signer
from arc_payables.pkcs11_signer import PKCS11PermitSigner
from arc_payables.security import EIP712PermitSigner, SignerBackendUnavailable, build_permit_signer


def _permit(**changes) -> PaymentPermit:
    values = {
        "payer": "0x1111111111111111111111111111111111111111",
        "token": "0x3600000000000000000000000000000000000000",
        "recipient": "0x2222222222222222222222222222222222222222",
        "amount_units": 250_000_000,
        "evidence_hash": "0x" + "ab" * 32,
        "payment_id": "0x" + "cd" * 32,
        "expiry": int(time.time()) + 300,
        "chain_id": 5_042_002,
        "guard_address": "0x3333333333333333333333333333333333333333",
    }
    values.update(changes)
    return PaymentPermit(**values)


def test_eip712_permit_signature_is_bound_to_all_material_fields():
    signer = EIP712PermitSigner("0x" + "42".zfill(64))
    permit = _permit()
    signature = signer.sign(permit)
    assert signer.verify(permit, signature)
    for changed in (
        _permit(recipient="0x4444444444444444444444444444444444444444"),
        _permit(amount_units=250_000_001),
        _permit(token="0x5555555555555555555555555555555555555555"),
        _permit(payment_id="0x" + "ef" * 32),
        _permit(evidence_hash="0x" + "ef" * 32),
        _permit(chain_id=1),
        _permit(guard_address="0x4444444444444444444444444444444444444444"),
    ):
        assert not signer.verify(changed, signature)


def test_eip712_invalid_signature_is_rejected():
    signer = EIP712PermitSigner("0x" + "42".zfill(64))
    other = EIP712PermitSigner(Account.create().key)
    permit = _permit()
    assert not signer.verify(permit, other.sign(permit))
    assert not signer.verify(permit, "not-a-signature")


@pytest.mark.parametrize("garbage", ["0x" + "00" * 65, "0x" + "ff" * 65, "0x" + "11" * 64 + "63", "0x1234", "0x", None])
def test_a_garbage_permit_signature_is_invalid_for_every_check(garbage):
    """The libraries raise five kinds of errors for these, and only some are ValueErrors."""
    signer = EIP712PermitSigner("0x" + "42".zfill(64))
    token_signer = object.__new__(PKCS11PermitSigner)  # verifying needs its address, not the token
    token_signer.address = signer.address
    permit = _permit()
    assert signer.verify(permit, garbage) is False
    assert token_signer.verify(permit, garbage) is False
    assert token_signer.verify(permit, signer.sign(permit)) is True
    assert _recovered_signer(asdict(permit), garbage) is None
    assert _recovered_signer(asdict(permit), signer.sign(permit)) == signer.address


@pytest.mark.parametrize("backend", ["kms", "vault"])
def test_an_unknown_signing_backend_never_falls_back_to_the_local_key(backend):
    settings = SimpleNamespace(signer_backend=backend, permit_signing_private_key="0x" + "42".zfill(64))
    with pytest.raises(SignerBackendUnavailable, match=backend):
        build_permit_signer(settings)


@pytest.mark.parametrize("length", [0, 31, 33])
def test_only_a_whole_digest_is_signed(length):
    with pytest.raises(ValueError, match="32-byte"):
        EIP712PermitSigner("0x" + "42".zfill(64)).sign_digest(b"x" * length)
