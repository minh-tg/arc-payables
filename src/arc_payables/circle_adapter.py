from __future__ import annotations

import base64
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from decimal import ROUND_CEILING, Decimal
from typing import Any
from urllib.parse import quote

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .crypto_utils import encrypt_circle_entity_secret
from .domain import (
    PAYMENTS_STOPPED,
    USDC_SCALE,
    PaymentPermit,
    PaymentStatus,
    PaymentSubmission,
    ScreeningStatus,
    TreasurySnapshot,
    add_operation_fee,
    utcnow,
)
from .evm import (
    decode_bool,
    decode_uint256,
    encode_allowance,
    encode_approve,
    encode_balance_of,
    encode_permit_call,
    encode_used,
)
from .ports import PaymentProvider, PermitSigner
from .settings import Settings

CIRCLE_API_BASE = "https://api.circle.com/v1/w3s"
CONTRACT_EXECUTION_PATH = "/developer/transactions/contractExecution"


def _decimal_or_none(value: Any) -> Decimal | None:
    """A non-negative finite decimal, or nothing. A fee that cannot be read is not guessed at."""
    try:
        amount = Decimal(str(value))
    except Exception:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def _native_units(amount: Decimal) -> int | None:
    """Native 18-decimal USDC as 6-decimal ERC-20 units, rounded up.

    Arc charges gas in the same USDC balance the token holds, so the native interface reports 18
    decimals and the token interface reports 6: one micro-USDC is 10**12 wei. Rounding up can only
    overstate our own cost, and it never reduces the supplier's amount.
    """
    if not amount.is_finite() or amount < 0:
        return None
    wei = int((amount * Decimal(10) ** 18).to_integral_value(rounding=ROUND_CEILING))
    return -(-wei // 10**12) if wei > 0 else 0


class CircleAdapterError(RuntimeError):
    def __init__(self, code: str, *, uncertain: bool = False):
        self.code = code
        self.uncertain = uncertain
        super().__init__(code)


class CircleNotificationKeyUnavailable(RuntimeError):
    """The signing key could not be fetched, so no notification can be verified right now."""


class CircleNotificationKeys:
    """Fetch and cache Circle's notification signing keys by key id.

    Keys come from the same API base the wallet uses and are cached for a short period. A 404 is an
    unknown key id, which the caller treats exactly like a bad signature so the route cannot be used
    to probe which key ids exist. Any other failure means the key could not be fetched, which is a
    different answer and a different status. The key value never reaches a log or a response.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        *,
        client: httpx.Client | None = None,
        cache_seconds: int = 3600,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.api_base = str(base_url or CIRCLE_API_BASE).rstrip("/")
        self.api_key = api_key
        self._client = client or httpx.Client(timeout=10.0)
        self._cache_seconds = max(0, int(cache_seconds))
        self._clock = clock
        self._cache: OrderedDict[str, tuple[float, str | None]] = OrderedDict()
        self._lock = threading.Lock()

    def public_key(self, key_id: str) -> str | None:
        """The base64 DER SubjectPublicKeyInfo key for this id, or None when Circle does not know it."""
        now = self._clock()
        with self._lock:
            cached = self._cache.get(key_id)
            if cached and cached[0] > now:
                self._cache.move_to_end(key_id)
                return cached[1]
            if cached:
                self._cache.pop(key_id, None)
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        try:
            response = self._client.get(
                f"{self.api_base}/notifications/publicKey/{quote(str(key_id), safe='')}", headers=headers
            )
        except Exception as exc:
            raise CircleNotificationKeyUnavailable("notification key request failed") from exc
        if response.status_code == 404:
            with self._lock:
                self._cache[key_id] = (self._clock() + 30, None)
                self._cache.move_to_end(key_id)
                while len(self._cache) > 256:
                    self._cache.popitem(last=False)
            return None
        if response.status_code >= 400:
            raise CircleNotificationKeyUnavailable("notification key request was refused")
        try:
            data = response.json().get("data") or {}
            key = data.get("publicKey") or data.get("public_key")
        except Exception as exc:
            raise CircleNotificationKeyUnavailable("notification key response was invalid") from exc
        if not key:
            raise CircleNotificationKeyUnavailable("notification key response held no key")
        with self._lock:
            self._cache[key_id] = (self._clock() + self._cache_seconds, str(key))
            self._cache.move_to_end(key_id)
            while len(self._cache) > 256:
                self._cache.popitem(last=False)
        return str(key)


def verify_notification_signature(body: bytes, signature: str, public_key: str) -> bool:
    """Verify a base64 DER ECDSA-SHA256 signature over the exact request bytes.

    The curve comes from the key itself, so the verification is the same for any curve Circle
    publishes. Every failure, including a malformed base64 value, is an unverified signature.
    """
    try:
        signature_bytes = base64.b64decode(signature, validate=True)
        der = base64.b64decode(public_key, validate=True)
        key = serialization.load_der_public_key(der)
        if not isinstance(key, ec.EllipticCurvePublicKey):
            return False
        key.verify(signature_bytes, body, ec.ECDSA(hashes.SHA256()))
    except Exception:
        return False
    return True


class CircleDeveloperControlledWalletProvider(PaymentProvider):
    """Circle W3S adapter constrained to one configured Arc smart wallet and guard on the configured network."""

    def __init__(
        self,
        settings: Settings,
        signer: PermitSigner,
        client: httpx.Client | None = None,
        rpc_client: httpx.Client | None = None,
    ):
        self.settings = settings
        self.signer = signer
        self.api = client or httpx.Client(timeout=15.0)
        self.rpc = rpc_client or httpx.Client(timeout=12.0)
        if not settings.circle_ready:
            raise CircleAdapterError("Circle configuration is incomplete")
        # Overridable so the documented integration can be exercised against the local
        # credential-free test executor as well as Circle's real API.
        self.api_base = (getattr(settings, "circle_api_base_url", None) or CIRCLE_API_BASE).rstrip("/")
        self.network = settings.network
        self.guard_address = self._checksum(settings.circle_guard_address or "")
        self.wallet_address = self._checksum(settings.circle_wallet_address or "")
        self._wallet_verified = False
        self._guard_verified = False

    def verify_configuration(self) -> None:
        """Prove the wallet, the guard and the chain without sending anything.

        These are exactly the three things ``submit_authorized`` checks before it signs, exposed so a
        setup screen reports them instead of an operator discovering them at the moment of payment.
        """
        self._assert_network()
        self._verify_wallet()
        self._verify_guard()

    def get_balance(self) -> TreasurySnapshot:
        self._assert_network()
        self._verify_wallet()
        data = self._eth_call(self.network.usdc, encode_balance_of(self.wallet_address))
        balance = decode_uint256(data)
        return TreasurySnapshot(
            balance,
            utcnow(),
            f"treasury:arc-{self.network.name}:usdc-balance",
            f"arc_{self.network.name}_usdc_balanceOf",
        )

    def screen_address(self, address: str | None) -> ScreeningStatus:
        # Circle's wallet transfer compliance result is transaction-scoped. No independent
        # address-screening integration is configured in this MVP; fail closed to review.
        return ScreeningStatus.UNAVAILABLE if address else ScreeningStatus.UNAVAILABLE

    def inspect_payment(self, payment: dict) -> PaymentSubmission:
        self._assert_network()
        self._verify_wallet()
        self._verify_guard()
        tx_id = payment.get("provider_transaction_id")
        stage = payment.get("provider_stage")
        if tx_id and stage == "guard":
            return self._circle_status(str(tx_id))
        if tx_id and stage in {"approve_reset", "approve"}:
            status = self._circle_status(str(tx_id))
            if status.status in {PaymentStatus.FAILED, PaymentStatus.UNCERTAIN, PaymentStatus.PENDING}:
                return status
            # A completed allowance operation is not the supplier payment. The provider
            # continues to the permit call using the same persisted operation keys.
        permit = PaymentPermit(**payment["permit"])
        already_used = self._guard_used(permit.payment_id)
        if already_used:
            return PaymentSubmission(
                PaymentStatus.UNCERTAIN, failure_code="ONCHAIN_PAYMENT_USED_HASH_REQUIRES_RECONCILIATION"
            )
        return PaymentSubmission(PaymentStatus.NOT_FOUND)

    def submit_authorized(
        self,
        payment: dict,
        on_transaction: Callable[[str, str], None] | None = None,
        may_send: Callable[[], bool] | None = None,
    ) -> PaymentSubmission:
        self._assert_network()
        self._verify_wallet()
        self._verify_guard()
        permit = PaymentPermit(**payment["permit"])
        self._validate_payment(payment, permit)

        # Every attempt first checks the contract nonce. A reused Circle UUID makes an
        # uncertain Circle API retry return the same operation rather than enqueue a new one.
        if self._guard_used(permit.payment_id):
            return PaymentSubmission(PaymentStatus.UNCERTAIN, failure_code="ONCHAIN_PAYMENT_ALREADY_USED")
        balance = self.get_balance()
        if balance.balance_units < permit.amount_units:
            return PaymentSubmission(PaymentStatus.FAILED, failure_code="INSUFFICIENT_USDC_BALANCE")
        native_balance = int(self._rpc("eth_getBalance", [self.wallet_address, "latest"]), 16)
        if native_balance <= 0:
            return PaymentSubmission(PaymentStatus.FAILED, failure_code="INSUFFICIENT_ARC_NATIVE_USDC_FOR_GAS")

        # Circle charges for every operation it executes on our behalf, and settling one
        # authorization can take up to three. Each is measured as it confirms and summed, so the
        # fee booked in the ledger is the whole cost rather than only the guarded call.
        fees: dict[str, int] = {}
        allowance = self._allowance()
        if allowance != permit.amount_units:
            if allowance > 0:
                reset = self._create_contract_execution(
                    contract=self.network.usdc,
                    call_data=encode_approve(self.guard_address, 0),
                    idempotency_key=payment["approve_reset_idempotency_key"],
                    payment_id=permit.payment_id,
                )
                if on_transaction:
                    on_transaction("approve_reset", reset)
                result = self._wait_transaction(reset)
                add_operation_fee(fees, "approve_reset", result.fee_units)
                if result.status != PaymentStatus.CONFIRMED:
                    return replace(result, fee_units=sum(fees.values()), fee_breakdown=dict(fees))
            approval = self._create_contract_execution(
                contract=self.network.usdc,
                call_data=encode_approve(self.guard_address, permit.amount_units),
                idempotency_key=payment["approve_idempotency_key"],
                payment_id=permit.payment_id,
            )
            if on_transaction:
                on_transaction("approve", approval)
            result = self._wait_transaction(approval)
            add_operation_fee(fees, "approve", result.fee_units)
            if result.status != PaymentStatus.CONFIRMED:
                return replace(result, fee_units=sum(fees.values()), fee_breakdown=dict(fees))
            if self._allowance() != permit.amount_units:
                return PaymentSubmission(
                    PaymentStatus.FAILED,
                    provider_transaction_id=approval,
                    failure_code="EXACT_ALLOWANCE_NOT_SET",
                    fee_units=sum(fees.values()),
                    fee_breakdown=dict(fees),
                )

        call_data = encode_permit_call(permit, payment["signature"])
        if may_send and not may_send():
            return PaymentSubmission(
                PaymentStatus.NOT_FOUND,
                failure_code=PAYMENTS_STOPPED,
                fee_units=sum(fees.values()) if fees else None,
                fee_breakdown=dict(fees) or None,
            )
        tx_id = self._create_contract_execution(
            contract=self.guard_address,
            call_data=call_data,
            idempotency_key=payment["payment_idempotency_key"],
            payment_id=permit.payment_id,
        )
        if on_transaction:
            on_transaction("guard", tx_id)
        settled = self._wait_transaction(tx_id)
        add_operation_fee(fees, "guard", settled.fee_units)
        return replace(settled, fee_units=sum(fees.values()), fee_breakdown=dict(fees))

    def _create_contract_execution(self, contract: str, call_data: str, idempotency_key: str, payment_id: str) -> str:
        # Circle requires a fresh RSA-OAEP ciphertext for every mutating W3S request.
        ciphertext = self._fresh_entity_secret_ciphertext()
        body = {
            "idempotencyKey": idempotency_key,
            "entitySecretCiphertext": ciphertext,
            "walletId": self.settings.circle_wallet_id,
            "contractAddress": contract,
            "callData": call_data,
            "feeLevel": "MEDIUM",
            "refId": payment_id,
        }
        payload = self._api_request("POST", CONTRACT_EXECUTION_PATH, json_body=body)
        data = payload.get("data", {})
        tx_id = data.get("id") or (data.get("transaction") or {}).get("id")
        if not tx_id:
            raise CircleAdapterError("Circle contract call response omitted transaction ID", uncertain=True)
        return str(tx_id)

    def _wait_transaction(self, tx_id: str) -> PaymentSubmission:
        deadline = time.monotonic() + self.settings.circle_confirmation_timeout_seconds
        last_state = "UNKNOWN"
        while time.monotonic() < deadline:
            result = self._circle_status(tx_id)
            if result.status in {PaymentStatus.CONFIRMED, PaymentStatus.FAILED, PaymentStatus.UNCERTAIN}:
                return result
            last_state = result.failure_code or "PENDING"
            time.sleep(max(0.05, self.settings.circle_poll_interval_seconds))
        return PaymentSubmission(
            PaymentStatus.PENDING, provider_transaction_id=tx_id, failure_code=f"CONFIRMATION_PENDING:{last_state}"
        )

    def _circle_status(self, tx_id: str) -> PaymentSubmission:
        try:
            payload = self._api_request("GET", f"/transactions/{tx_id}")
        except CircleAdapterError as exc:
            if exc.uncertain:
                return PaymentSubmission(PaymentStatus.UNCERTAIN, provider_transaction_id=tx_id, failure_code=exc.code)
            raise
        data = payload.get("data", {})
        transaction = data.get("transaction", data)
        state = str(transaction.get("state") or "UNKNOWN").upper()
        tx_hash = transaction.get("txHash") or transaction.get("transactionHash")
        fee_units = self._fee_units(transaction)
        if state == "COMPLETE":
            if not tx_hash:
                return PaymentSubmission(
                    PaymentStatus.UNCERTAIN,
                    provider_transaction_id=tx_id,
                    fee_units=fee_units,
                    failure_code="COMPLETE_WITHOUT_TX_HASH",
                )
            return PaymentSubmission(PaymentStatus.CONFIRMED, str(tx_hash), tx_id, fee_units)
        if state in {"FAILED", "DENIED", "CANCELLED"}:
            return PaymentSubmission(
                PaymentStatus.FAILED, str(tx_hash) if tx_hash else None, tx_id, fee_units, f"CIRCLE_{state}"
            )
        if state == "CONFIRMED":
            # Circle documents CONFIRMED as an intermediate state; only COMPLETE is final.
            return PaymentSubmission(
                PaymentStatus.PENDING,
                str(tx_hash) if tx_hash else None,
                tx_id,
                fee_units,
                "CIRCLE_CONFIRMED_NOT_COMPLETE",
            )
        return PaymentSubmission(
            PaymentStatus.PENDING, str(tx_hash) if tx_hash else None, tx_id, fee_units, f"CIRCLE_{state}"
        )

    def _fresh_entity_secret_ciphertext(self) -> str:
        try:
            data = self._api_request("GET", "/config/entity/publicKey").get("data", {})
            public_key = data.get("publicKey") or data.get("public_key")
            if not public_key:
                raise CircleAdapterError("Circle public key response is invalid")
            return encrypt_circle_entity_secret(self.settings.circle_entity_secret or "", str(public_key))
        except CircleAdapterError:
            raise
        except Exception as exc:
            raise CircleAdapterError("Could not encrypt Circle entity secret") from exc

    def _validate_payment(self, payment: dict, permit: PaymentPermit) -> None:
        if not self.signer.verify(permit, payment["signature"]):
            raise CircleAdapterError("Payment permit signature is invalid")
        expected = (
            permit.payer.lower() == self.wallet_address.lower()
            and permit.token.lower() == self.network.usdc.lower()
            and permit.chain_id == self.network.chain_id
            and permit.guard_address.lower() == self.guard_address.lower()
        )
        if not expected:
            raise CircleAdapterError(f"Payment permit does not match the configured {self.network.label} domain")
        if not uuid.UUID(payment["payment_idempotency_key"]).version == 4:
            raise CircleAdapterError("Circle payment idempotency key must be a UUID v4")

    def _verify_wallet(self) -> None:
        if self._wallet_verified:
            return
        wallet_id = str(self.settings.circle_wallet_id)
        try:
            data = self._api_request("GET", f"/wallets/{wallet_id}").get("data", {})
        except CircleAdapterError:
            raise
        wallet = data.get("wallet", data)
        address = wallet.get("address") or wallet.get("walletAddress")
        blockchain = str(wallet.get("blockchain") or wallet.get("chain") or "").upper()
        account_type = str(wallet.get("accountType") or wallet.get("account_type") or "").upper()
        if (
            not address
            or address.lower() != self.wallet_address.lower()
            or blockchain != self.network.circle_blockchain
        ):
            raise CircleAdapterError(f"Configured Circle wallet is not the expected {self.network.label} wallet")
        if account_type != "SCA":
            raise CircleAdapterError(
                "The configured Arc wallet must be explicitly identified as a Circle SCA for the guarded execution path"
            )
        self._wallet_verified = True

    def _verify_guard(self) -> None:
        if self._guard_verified:
            return
        signer_data = self._eth_call(self.guard_address, "0x" + self._selector("policySigner()"))
        token_data = self._eth_call(self.guard_address, "0x" + self._selector("paymentToken()"))
        onchain_signer = "0x" + signer_data[-40:]
        onchain_token = "0x" + token_data[-40:]
        if onchain_signer.lower() != self.signer.address.lower() or onchain_token.lower() != self.network.usdc.lower():
            raise CircleAdapterError(
                f"Guard contract signer or token does not match the configured {self.network.label} policy"
            )
        self._guard_verified = True

    def _allowance(self) -> int:
        return decode_uint256(
            self._eth_call(self.network.usdc, encode_allowance(self.wallet_address, self.guard_address))
        )

    def _guard_used(self, payment_id: str) -> bool:
        return decode_bool(self._eth_call(self.guard_address, encode_used(payment_id)))

    def _eth_call(self, to: str, data: str) -> str:
        result = self._rpc("eth_call", [{"to": to, "data": data}, "latest"])
        if not isinstance(result, str) or not result.startswith("0x"):
            raise CircleAdapterError("Arc RPC returned an invalid eth_call result", uncertain=True)
        return result

    def _assert_network(self) -> None:
        chain_id = int(self._rpc("eth_chainId", []), 16)
        if chain_id != self.network.chain_id:
            raise CircleAdapterError(f"Configured RPC endpoint is not {self.network.label}; refusing to sign or submit")

    def _rpc(self, method: str, params: list) -> Any:
        try:
            response = self.rpc.post(
                self.settings.circle_rpc_url or self.network.rpc_url,
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("error"):
                raise CircleAdapterError(f"Arc RPC {method} failed", uncertain=method not in {"eth_chainId"})
            return payload["result"]
        except CircleAdapterError:
            raise
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            raise CircleAdapterError(f"Arc RPC {method} unavailable", uncertain=True) from exc

    def _api_request(self, method: str, path: str, json_body: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self.settings.circle_api_key}", "Accept": "application/json"}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = self.api.request(method, f"{self.api_base}{path}", headers=headers, json=json_body)
        except httpx.TimeoutException as exc:
            raise CircleAdapterError("Circle API request timed out", uncertain=method == "POST") from exc
        except httpx.HTTPError as exc:
            raise CircleAdapterError("Circle API request failed", uncertain=method == "POST") from exc
        if response.status_code >= 500:
            raise CircleAdapterError(f"Circle API returned HTTP {response.status_code}", uncertain=method == "POST")
        if response.status_code >= 400:
            raise CircleAdapterError(f"Circle API rejected the request (HTTP {response.status_code})")
        try:
            payload = response.json()
        except ValueError as exc:
            raise CircleAdapterError("Circle API returned invalid JSON", uncertain=method == "POST") from exc
        if not isinstance(payload, dict):
            raise CircleAdapterError("Circle API returned an invalid response", uncertain=method == "POST")
        return payload

    @staticmethod
    def _fee_units(transaction: dict) -> int | None:
        """The network fee in 6-decimal USDC units, or ``None`` when Circle did not report one.

        Circle has two shapes. The explicit ``networkFeeUsdc`` object states its own currency and
        decimals, so it is read as written. The scalar ``networkFee`` does not, and this adapter
        previously refused to read it at all, which left every Circle settlement unbookable with
        ``NETWORK_FEE_UNAVAILABLE``. A live Arc Testnet operation settled the question: the scalar
        carries 18 decimal places, which 6-decimal token units cannot produce, and it agrees with
        native gas accounting, where one micro-USDC is 10**12 wei.
        """
        explicit = transaction.get("networkFeeUsdc")
        if isinstance(explicit, dict):
            units = CircleDeveloperControlledWalletProvider._stated_fee_units(explicit)
            if units is not None:
                return units
        return CircleDeveloperControlledWalletProvider._native_fee_units(transaction.get("networkFee"))

    @staticmethod
    def _stated_fee_units(fee: dict) -> int | None:
        """A fee object that declares its own currency and scale."""
        if str(fee.get("currency") or "").upper() != "USDC":
            return None
        try:
            raw: Any = fee.get("decimals")
            decimals = int(raw)
        except (TypeError, ValueError):
            return None
        amount = _decimal_or_none(fee.get("amount"))
        if amount is None:
            return None
        if decimals == 6:
            # Only an amount the token scale can express exactly is a fee we can book as written.
            scaled = amount * USDC_SCALE
            return int(scaled) if scaled == scaled.to_integral_value() else None
        if decimals == 18:
            return _native_units(amount)
        return None

    @staticmethod
    def _native_fee_units(value: Any) -> int | None:
        """A scalar fee in native 18-decimal USDC, rounded up the way the local executor rounds."""
        if value is None:
            return None
        if isinstance(value, dict):
            return CircleDeveloperControlledWalletProvider._stated_fee_units(value)
        amount = _decimal_or_none(value)
        return None if amount is None else _native_units(amount)

    @staticmethod
    def _checksum(address: str) -> str:
        if len(address) != 42 or not address.startswith("0x"):
            raise CircleAdapterError("Configured Circle wallet or guard address is invalid")
        try:
            int(address[2:], 16)
        except ValueError as exc:
            raise CircleAdapterError("Configured Circle wallet or guard address is invalid") from exc
        return address

    @staticmethod
    def _selector(signature: str) -> str:
        from eth_utils import keccak

        return keccak(text=signature)[:4].hex()
