from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

from eth_account import Account
from eth_account.messages import encode_defunct, encode_typed_data

from .domain import PaymentPermit

if TYPE_CHECKING:
    from .ports import PermitSigner


class SignerBackendUnavailable(RuntimeError):
    """Raised when the configured signing backend cannot produce permits."""


PERMIT_TYPES = {
    "Permit": [
        {"name": "payer", "type": "address"},
        {"name": "token", "type": "address"},
        {"name": "recipient", "type": "address"},
        {"name": "amount", "type": "uint256"},
        {"name": "evidenceHash", "type": "bytes32"},
        {"name": "paymentId", "type": "bytes32"},
        {"name": "expiry", "type": "uint64"},
    ]
}


def permit_typed_message(permit: PaymentPermit):
    return encode_typed_data(
        domain_data={
            "name": "ArcPayables",
            "version": "1",
            "chainId": permit.chain_id,
            "verifyingContract": permit.guard_address,
        },
        message_types=PERMIT_TYPES,
        message_data=permit.as_message(),
    )


class EIP712PermitSigner:
    """Policy-only EIP-712 signer backed by an environment-provided key.

    This is the MVP backend. It is a `PermitSigner` implementation so an HSM/KMS-backed
    key can replace it without the authorization logic changing. The signing credential
    lives only inside the payment authorization service: `DecisionAgent` never receives a
    signer, and the workflow never places a signer or key inside agent context.
    """

    backend = "env"

    def __init__(self, private_key: str | bytes):
        self._private_key = private_key
        self.address = Account.from_key(private_key).address

    def sign(self, permit: PaymentPermit) -> str:
        message = permit_typed_message(permit)
        signed = Account.sign_message(message, private_key=self._private_key)
        return "0x" + bytes(signed.signature).hex()

    def verify(self, permit: PaymentPermit, signature: str) -> bool:
        return (recover_permit_signer(permit, signature) or "").lower() == self.address.lower()

    def sign_digest(self, digest: bytes) -> str:
        """Sign a 32-byte digest, used to anchor the audit chain to this key.

        The chain is hash-linked on its own, which only catches partial edits: anyone able to
        rewrite every row could recompute the whole chain. Signing each entry means a rewritten
        record can be detected by anyone holding the log, without them holding the key.
        """
        if len(digest) != 32:
            raise ValueError("sign_digest expects a 32-byte digest")
        signed = Account.sign_message(encode_defunct(primitive=digest), private_key=self._private_key)
        return "0x" + bytes(signed.signature).hex()


def _check_pinned_address(settings, address: str) -> None:
    """Refuse to start when the key does not match the pinned expected address."""
    pinned = (getattr(settings, "permit_signing_address", None) or "").strip()
    if pinned and pinned.lower() != address.lower():
        raise SignerBackendUnavailable(
            "The policy signing key does not match PERMIT_SIGNING_ADDRESS; refusing to sign."
        )


def recover_permit_signer(permit: PaymentPermit, signature: str) -> str | None:
    """Address that signed a permit, or None when the signature is unusable."""
    try:
        return Account.recover_message(permit_typed_message(permit), signature=signature)
    except Exception:
        # Garbage makes the libraries raise ValueError, TypeError, IndexError, BadSignature or ValidationError,
        # depending on its bytes. Whatever the reason, nobody signed this.
        return None


@lru_cache(maxsize=100_000)
def recover_digest_signer(digest: bytes, signature: str) -> str | None:
    """Address that signed a 32-byte digest, or None when the signature is unusable.

    One recovery takes milliseconds and the console verifies the whole history on every page, so answers are
    kept. The answer depends on nothing but the two arguments, and callers compute the digest anew each time.
    """
    try:
        return Account.recover_message(encode_defunct(primitive=digest), signature=signature)
    except Exception:  # as in recover_permit_signer
        return None


def build_permit_signer(settings, private_key: str | None = None) -> PermitSigner:
    """Construct the configured policy signer.

    `SIGNER_BACKEND=env` uses ``PERMIT_SIGNING_PRIVATE_KEY``. A `kms` backend is
    deliberately not faked: an unimplemented key backend must fail closed rather than
    silently fall back to a local key.
    """
    backend = (getattr(settings, "signer_backend", "env") or "env").lower()
    if backend == "pkcs11":
        from .pkcs11_signer import build_pkcs11_signer

        return build_pkcs11_signer(settings)
    if backend == "kms":
        raise SignerBackendUnavailable(
            "The kms signer backend is not implemented. Use SIGNER_BACKEND=env for an "
            "environment key or SIGNER_BACKEND=pkcs11 for a PKCS#11 token."
        )
    if backend != "env":
        raise SignerBackendUnavailable(f"Unknown SIGNER_BACKEND {backend!r}; expected 'env', 'pkcs11' or 'kms'.")
    key = private_key or getattr(settings, "permit_signing_private_key", None)
    if not key:
        raise SignerBackendUnavailable("PERMIT_SIGNING_PRIVATE_KEY is required when SIGNER_BACKEND=env.")
    try:
        signer = EIP712PermitSigner(key)
    except Exception:
        # Named without the cause: the library's message may quote part of the value.
        raise SignerBackendUnavailable("PERMIT_SIGNING_PRIVATE_KEY is not a valid 32-byte hex key.") from None
    _check_pinned_address(settings, signer.address)
    return signer
