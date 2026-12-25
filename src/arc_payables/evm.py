from __future__ import annotations

from eth_abi import decode, encode
from eth_utils import keccak

from .domain import PaymentPermit

PERMIT_ABI_SIGNATURE = "pay((address,address,address,uint256,bytes32,bytes32,uint64),bytes)"


OLD_CONTRACT = (
    "the contract at the guard address is the old kind, which does not hold the payment money itself. "
    "Deploy PaymentVault and move the money there, the steps are in docs/operations.md"
)
TREASURER_IS_THE_WALLET = (
    "the paying wallet is also the contract's treasurer, so whoever steals the wallet can take all the money out. "
    "Deploy the contract again with another treasurer"
)
SIGNER_IS_THE_WALLET = (
    "the paying wallet is also the key that signs permits, so one stolen key is enough to pay out up to the limits. "
    "Use another wallet"
)


def contract_problem(error: Exception) -> str | None:
    """What is wrong with the configured contract, if that is why the provider refused. Other errors stay in the log."""
    return next(
        (text for text in (OLD_CONTRACT, TREASURER_IS_THE_WALLET, SIGNER_IS_THE_WALLET) if text in str(error)), None
    )


def selector(signature: str) -> bytes:
    return keccak(text=signature)[:4]


def bytes32(value: str | bytes) -> bytes:
    """Normalise a 32-byte value for ABI encoding.

    Permit hashes and payment ids travel as hex strings, but eth_abi requires raw bytes for
    ``bytes32``. Passing the string straight through raises EncodingTypeError at submission
    time, so encode it here where every caller gets the same treatment.
    """
    if isinstance(value, bytes):
        raw = value
    else:
        raw = bytes.fromhex(value.removeprefix("0x"))
    if len(raw) != 32:
        raise ValueError(f"expected 32 bytes, got {len(raw)}")
    return raw


def encode_permit_call(permit: PaymentPermit, signature: str) -> str:
    signature_bytes = bytes.fromhex(signature.removeprefix("0x"))
    values = (
        permit.payer,
        permit.token,
        permit.recipient,
        permit.amount_units,
        bytes32(permit.evidence_hash),
        bytes32(permit.payment_id),
        permit.expiry,
    )
    payload = selector(PERMIT_ABI_SIGNATURE) + encode(
        ["(address,address,address,uint256,bytes32,bytes32,uint64)", "bytes"],
        [values, signature_bytes],
    )
    return "0x" + payload.hex()


def encode_balance_of(owner: str) -> str:
    return "0x" + (selector("balanceOf(address)") + encode(["address"], [owner])).hex()


def encode_used(payment_id: str) -> str:
    return "0x" + (selector("used(bytes32)") + encode(["bytes32"], [bytes32(payment_id)])).hex()


def decode_uint256(result: str) -> int:
    return int(decode(["uint256"], bytes.fromhex(result.removeprefix("0x")))[0])


def decode_bool(result: str) -> bool:
    return bool(decode(["bool"], bytes.fromhex(result.removeprefix("0x")))[0])
