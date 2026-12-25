"""Arc executor that holds the payer key locally instead of at Circle.

This is the same payment path as the Circle adapter, one call of ``PaymentVault.pay`` with a policy-signed
permit, but the caller is an EOA whose key lives in the environment. It exists so the flow can be exercised on
Arc Testnet, and developed against, without Circle credentials; it is not a replacement for
Developer-Controlled Wallets in production, where the key should not sit next to the backend.

The money is in the contract. The wallet only pays for gas.

What it deliberately keeps identical to the Circle path:

* The configured Arc network only, asserted from the node's ``eth_chainId`` before anything is sent.
* The contract's own limits, which bound every payment.
* The transaction hash is persisted before waiting for a receipt, so a crash mid-submission
  is recoverable rather than a reason to send a second payment.
* Reverts are pre-flighted with ``eth_call`` and reported with the contract's own error name
  instead of costing gas and returning a bare failure.

The fee is the measured gas cost. Arc pays gas in native USDC at 18 decimals while the ERC-20
interface is 6 decimals; they are the same balance, so the measured cost is converted to
6-decimal units and rounded up. The supplier's amount is never touched by it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import httpx
from eth_abi import encode as abi_encode
from eth_account import Account
from eth_utils import keccak, to_checksum_address

from .domain import (
    PAYMENTS_STOPPED,
    PaymentPermit,
    PaymentStatus,
    PaymentSubmission,
    ScreeningStatus,
    TreasurySnapshot,
    add_operation_fee,
    utcnow,
)
from .evm import (
    OLD_CONTRACT,
    SIGNER_IS_THE_WALLET,
    TREASURER_IS_THE_WALLET,
    decode_bool,
    decode_uint256,
    encode_balance_of,
    encode_permit_call,
    encode_used,
    selector,
)

#: Guard errors mapped to stable provider failure codes.
GUARD_ERROR_CODES = {
    "InvalidConfiguration()": "GUARD_INVALID_CONFIGURATION",
    "UnsupportedChain()": "GUARD_UNSUPPORTED_CHAIN",
    "InvalidPayer()": "GUARD_INVALID_PAYER",
    "InvalidToken()": "GUARD_INVALID_TOKEN",
    "InvalidRecipient()": "GUARD_INVALID_RECIPIENT",
    "InvalidPermit()": "GUARD_INVALID_PERMIT",
    "ExpiredPermit()": "PERMIT_EXPIRED",
    "PaymentAlreadyUsed()": "ONCHAIN_PAYMENT_ALREADY_USED",
    "InvalidSignature()": "PERMIT_SIGNATURE_REJECTED",
    "PerPaymentCapExceeded()": "GUARD_PER_PAYMENT_CAP_EXCEEDED",
    "EpochCapExceeded()": "GUARD_EPOCH_BUDGET_EXCEEDED",
    "RecipientEpochCapExceeded()": "GUARD_RECIPIENT_BUDGET_EXCEEDED",
    "TokenTransferFailed()": "GUARD_TOKEN_TRANSFER_FAILED",
}
ERROR_BY_SELECTOR = {selector(signature).hex(): code for signature, code in GUARD_ERROR_CODES.items()}
PAYMENT_EXECUTED_TOPIC = "0x" + keccak(text="PaymentExecuted(bytes32,bytes32,address,address,address,uint256)").hex()

#: Blocks asked for in one search. The public node refuses more than this.
LOG_CHUNK_BLOCKS = 10_000


class LocalPaymentError(RuntimeError):
    def __init__(self, message: str, *, uncertain: bool = False, code: str | None = None):
        self.uncertain = uncertain
        self.code = code
        super().__init__(message)


class LocalKeyPaymentProvider:
    """`PaymentProvider` backed by a locally held payer key on the configured Arc network."""

    def __init__(self, settings, signer=None):
        self.settings = settings
        self.signer = signer
        if not settings.local_payment_private_key:
            raise LocalPaymentError("LOCAL_PAYMENT_PRIVATE_KEY is required for the local executor")
        self._account = Account.from_key(settings.local_payment_private_key)
        self.payer_address = to_checksum_address(self._account.address)
        configured = getattr(settings, "local_payment_address", None)
        if configured and to_checksum_address(configured) != self.payer_address:
            raise LocalPaymentError("LOCAL_PAYMENT_ADDRESS does not match LOCAL_PAYMENT_PRIVATE_KEY")
        self.rpc_url = str(settings.local_payment_rpc_url).rstrip("/")
        self.guard_address = to_checksum_address(str(settings.local_payment_guard_address))
        self.network = settings.network
        self.token_address = to_checksum_address(self.network.usdc)
        self.timeout = float(getattr(settings, "local_payment_timeout_seconds", 20.0))
        self.receipt_timeout = float(getattr(settings, "local_payment_receipt_timeout_seconds", 90.0))
        self.lookback = int(getattr(settings, "local_payment_log_lookback_blocks", 20_000))
        self._client = httpx.Client(timeout=self.timeout)
        self._chain_verified = False

    @property
    def wallet_address(self) -> str:
        """Payer address, named to match the payment provider port used by the workflow."""
        return self.payer_address

    # -- JSON-RPC ------------------------------------------------------------------------

    def close(self) -> None:
        self._client.close()

    def _rpc(self, method: str, params: list, *, allow_error: bool = False) -> Any:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        try:
            response = self._client.post(self.rpc_url, json=payload)
        except httpx.HTTPError as exc:
            raise LocalPaymentError(f"Arc RPC {method} failed at the transport level", uncertain=True) from exc
        if response.status_code >= 400:
            raise LocalPaymentError(f"Arc RPC {method} returned HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise LocalPaymentError(f"Arc RPC {method} returned invalid JSON", uncertain=True) from exc
        if "error" in body:
            if allow_error:
                return body["error"]
            error = body["error"] or {}
            raise LocalPaymentError(f"Arc RPC {method} rejected the request: {error.get('message', 'unknown')}")
        return body.get("result")

    def _eth_call(self, to: str, data: str) -> str:
        result = self._rpc("eth_call", [{"to": to, "data": data}, "latest"])
        if not isinstance(result, str):
            raise LocalPaymentError("eth_call returned no data")
        return result

    def assert_arc_network(self) -> None:
        """Fail closed unless the node really is the configured Arc network.

        Checked from the node rather than from configuration, so a mistyped RPC URL cannot send a
        payment signed for one network to another chain, testnet and mainnet included.
        """
        if self._chain_verified:
            return
        chain_id = int(self._rpc("eth_chainId", []), 16)
        if chain_id != self.network.chain_id:
            raise LocalPaymentError(
                f"refusing to transact: node chain id {chain_id} is not {self.network.label} ({self.network.chain_id})"
            )
        code = self._rpc("eth_getCode", [self.guard_address, "latest"])
        if not code or code == "0x":
            raise LocalPaymentError("no contract code at LOCAL_PAYMENT_GUARD_ADDRESS")
        treasurer = self._rpc(
            "eth_call",
            [{"to": self.guard_address, "data": "0x" + selector("treasurer()").hex()}, "latest"],
            allow_error=True,
        )
        if isinstance(treasurer, dict) and "revert" not in str(treasurer.get("message") or "").lower():
            raise LocalPaymentError(f"Arc RPC eth_call rejected the request: {treasurer.get('message', 'unknown')}")
        if not isinstance(treasurer, str) or len(treasurer) != 66:
            raise LocalPaymentError(OLD_CONTRACT)
        if treasurer[-40:].lower() == self.payer_address[2:].lower():
            raise LocalPaymentError(TREASURER_IS_THE_WALLET)
        if self.signer.address.lower() == self.payer_address.lower():
            raise LocalPaymentError(SIGNER_IS_THE_WALLET)
        self._chain_verified = True

    # The setup screen and older callers asked for this name; it checks the configured network.
    assert_arc_testnet = assert_arc_network

    # -- provider interface --------------------------------------------------------------

    def get_balance(self) -> TreasurySnapshot:
        self.assert_arc_network()
        units = decode_uint256(self._eth_call(self.token_address, encode_balance_of(self.guard_address)))
        return TreasurySnapshot(
            units, utcnow(), f"treasury:arc-{self.network.name}:usdc-balance", f"arc_{self.network.name}_usdc_balanceOf"
        )

    def native_gas_balance(self) -> int:
        return int(self._rpc("eth_getBalance", [self.payer_address, "latest"]), 16)

    def chain_time(self) -> int:
        """The time of the newest block. Contracts go by it."""
        return int(self._rpc("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)

    def screen_address(self, address: str | None) -> ScreeningStatus:  # pragma: no cover - mirrors Circle adapter
        # No independent screening integration is configured here either; fail closed to review.
        return ScreeningStatus.UNAVAILABLE

    def remaining_budget(self, recipient: str) -> int | None:
        """Budget the guard still allows this epoch, read from the chain.

        Informational: the contract is the authority. Returns None when the guard predates
        the budget feature rather than guessing a number.
        """
        try:
            data = (
                "0x"
                + selector("remainingEpochBudget(address)").hex()
                + abi_encode(["address"], [to_checksum_address(recipient)]).hex()
            )
            return decode_uint256(self._eth_call(self.guard_address, data))
        except (LocalPaymentError, ValueError):
            # No budget view on this guard: report nothing rather than guessing a number.
            return None

    def inspect_payment(self, payment: dict) -> PaymentSubmission:
        """Resolve a payment that may or may not have landed, without sending anything."""
        self.assert_arc_network()
        permit = PaymentPermit(**payment["permit"])
        tx_hash = payment.get("provider_transaction_id")
        stage = payment.get("provider_stage")
        if tx_hash and stage == "approve":
            # Only payments from before PaymentVault have this step. It is not the supplier payment; continue below.
            status = self._status_from_receipt(str(tx_hash))
            if status.status in {PaymentStatus.FAILED, PaymentStatus.UNCERTAIN}:
                return status
        return self._outcome(permit, str(tx_hash) if tx_hash and stage == "guard" else None)

    def _outcome(self, permit: PaymentPermit, tx_hash: str | None = None) -> PaymentSubmission:
        """What became of this permit, by the transaction we know and by the contract it was signed for.

        The same permit can be in two transactions, when the answer to the first one got lost. The second one then
        reverts because the first one paid, so a reverted transaction proves nothing until the contract is asked. The
        contract asked is the one in the permit: after a change to a new contract, the new one does not know an older
        payment, and "not found" would let it be paid a second time.
        """
        found = self._status_from_receipt(tx_hash) if tx_hash else PaymentSubmission(PaymentStatus.NOT_FOUND)
        if found.status == PaymentStatus.CONFIRMED or not self._guard_used(permit.payment_id, permit.guard_address):
            return found
        paid_by = self._find_payment_transaction(permit)
        if paid_by:
            settled = self._status_from_receipt(paid_by)
            # The contract's own log names this transaction, so it paid, whether or not its fee can be read now.
            return (
                settled
                if settled.status == PaymentStatus.CONFIRMED
                else replace(settled, status=PaymentStatus.CONFIRMED, transaction_hash=paid_by, failure_code=None)
            )
        # The money moved but the transaction is not visible in the search window: this
        # must be reconciled by a human, never retried.
        # The transaction we know stays on record, so its receipt is asked for again.
        return PaymentSubmission(
            PaymentStatus.UNCERTAIN,
            transaction_hash=tx_hash,
            provider_transaction_id=tx_hash,
            failure_code="ONCHAIN_PAYMENT_USED_HASH_REQUIRES_RECONCILIATION",
        )

    def _refused(self, permit: PaymentPermit, code: str) -> PaymentSubmission:
        """A refusal before sending, unless an earlier try with this permit went through after all."""
        outcome = self._outcome(permit)
        if outcome.status == PaymentStatus.NOT_FOUND:
            return PaymentSubmission(PaymentStatus.FAILED, failure_code=code)
        return outcome

    def submit_authorized(
        self,
        payment: dict,
        on_transaction: Callable[[str, str], None] | None = None,
        may_send: Callable[[], bool] | None = None,
    ) -> PaymentSubmission:
        self.assert_arc_network()
        permit = PaymentPermit(**payment["permit"])
        self._validate_payment(payment, permit)

        if self._guard_used(permit.payment_id):
            return self._outcome(permit)

        balance = self.get_balance()
        if balance.balance_units < permit.amount_units:
            return self._refused(permit, "INSUFFICIENT_USDC_BALANCE")
        if self.native_gas_balance() <= 0:
            return self._refused(permit, "INSUFFICIENT_ARC_NATIVE_USDC_FOR_GAS")

        # Pre-flight from on-chain state, so a payment that cannot succeed is refused without
        # spending gas and is reported with the guard's own reason. The contract remains the
        # authority; these reads only describe what it would decide.
        guard_code = self.guard_precondition_failure(permit)
        if guard_code:
            return self._refused(permit, guard_code)

        # Simulate the exact call, so anything unforeseen is caught before gas is spent.
        call_data = encode_permit_call(permit, str(payment["signature"]))
        revert_code = self._simulate(call_data)
        if revert_code:
            return self._refused(permit, revert_code)

        settled = self._send_and_wait(permit, call_data, on_transaction, may_send)
        if settled.fee_units is None:
            return settled  # Not known yet. A zero would be booked as a measured fee.
        fees = add_operation_fee({}, "guard", settled.fee_units)
        return replace(settled, fee_units=sum(fees.values()), fee_breakdown=fees)

    def guard_precondition_failure(self, permit: PaymentPermit) -> str | None:
        """Why the guard would refuse this permit, read from the chain; or None.

        Each check mirrors something the contract enforces. None of them replace it: the
        on-chain call is still the decision, and this only avoids paying gas to learn it.
        """
        if self._guard_paused():
            return "GUARD_PAUSED"
        if self._guard_used(permit.payment_id):
            return "ONCHAIN_PAYMENT_ALREADY_USED"
        if self._read_address("policySigner()").lower() != str(getattr(self.signer, "address", "")).lower():
            return "GUARD_POLICY_SIGNER_MISMATCH"
        if self._read_address("paymentToken()").lower() != self.token_address.lower():
            return "GUARD_TOKEN_MISMATCH"
        latest = self._rpc("eth_getBlockByNumber", ["latest", False]) or {}
        if int(latest.get("timestamp", "0x0"), 16) >= permit.expiry:
            return "PERMIT_EXPIRED"
        cap = self._read_uint("perPaymentCap()")
        if cap and permit.amount_units > cap:
            return "GUARD_PER_PAYMENT_CAP_EXCEEDED"
        remaining = self.remaining_budget(permit.recipient)
        if remaining is not None and permit.amount_units > remaining:
            return "GUARD_EPOCH_BUDGET_EXCEEDED"
        return None

    def _guard_paused(self) -> bool:
        return decode_bool(self._eth_call(self.guard_address, "0x" + selector("paused()").hex()))

    def guard_epoch_spent(self) -> int | None:
        """USDC units the guard has counted in the current epoch, read from the chain."""
        try:
            from eth_abi import encode as abi_encode

            now = int(time.time())
            epoch_data = "0x" + selector("epochAt(uint256)").hex() + abi_encode(["uint256"], [now]).hex()
            epoch = decode_uint256(self._eth_call(self.guard_address, epoch_data))
            spent_data = "0x" + selector("epochSpent(uint64)").hex() + abi_encode(["uint64"], [epoch]).hex()
            return decode_uint256(self._eth_call(self.guard_address, spent_data))
        except (LocalPaymentError, ValueError, TypeError):
            return None

    def guard_limits(self) -> dict[str, int] | None:
        """The deployed guard's budgets, read from the chain; None if it cannot be read.

        Exposed publicly so a preflight can refuse a payment the contract would reject, rather
        than spending gas to discover it.
        """
        try:
            return {
                "per_payment_cap": self._read_uint("perPaymentCap()"),
                "epoch_cap": self._read_uint("epochCap()"),
                "recipient_epoch_cap": self._read_uint("recipientEpochCap()"),
                "epoch_length": self._read_uint("epochLength()"),
                "paused": 1 if self._guard_paused() else 0,
            }
        except LocalPaymentError:
            return None

    def _read_address(self, signature: str) -> str:
        result = self._eth_call(self.guard_address, "0x" + selector(signature).hex())
        return to_checksum_address("0x" + result[-40:])

    def _read_uint(self, signature: str) -> int:
        return decode_uint256(self._eth_call(self.guard_address, "0x" + selector(signature).hex()))

    # -- internals -----------------------------------------------------------------------

    def _validate_payment(self, payment: dict, permit: PaymentPermit) -> None:
        if permit.payer.lower() != self.payer_address.lower():
            raise LocalPaymentError("permit payer is not this executor's address")
        if permit.token.lower() != self.token_address.lower():
            raise LocalPaymentError(f"permit token is not {self.network.label} USDC")
        if permit.guard_address.lower() != self.guard_address.lower():
            raise LocalPaymentError("permit guard address is not the configured guard")
        if permit.chain_id != self.network.chain_id:
            raise LocalPaymentError(f"permit chain id is not {self.network.label}")
        if not payment.get("signature"):
            raise LocalPaymentError("payment is missing the policy signature")

    def _simulate(self, call_data: str) -> str | None:
        error = self._rpc(
            "eth_call",
            [{"from": self.payer_address, "to": self.guard_address, "data": call_data}, "latest"],
            allow_error=True,
        )
        if not isinstance(error, dict):
            return None
        data = str(error.get("data") or "")
        message = str(error.get("message") or "")
        for candidate in (data, message):
            selector_hex = candidate[2:10].lower() if candidate.startswith("0x") and len(candidate) >= 10 else ""
            if selector_hex in ERROR_BY_SELECTOR:
                return ERROR_BY_SELECTOR[selector_hex]
        # A plain revert, typically the token refusing the transfer.
        if "revert" in message.lower() or data:
            return "GUARD_CALL_REVERTED"
        return None

    def _guard_used(self, payment_id: str, guard: str | None = None) -> bool:
        return decode_bool(self._eth_call(guard or self.guard_address, encode_used(payment_id)))

    def _fee_fields(self) -> dict:
        latest = self._rpc("eth_getBlockByNumber", ["latest", False]) or {}
        base_fee = int(latest.get("baseFeePerGas") or "0x0", 16)
        if base_fee > 0:
            tip = 10**9
            return {"maxFeePerGas": base_fee * 2 + tip, "maxPriorityFeePerGas": tip}
        gas_price = int(self._rpc("eth_gasPrice", []), 16)
        return {"gasPrice": gas_price}

    def _nonce(self) -> int:
        return int(self._rpc("eth_getTransactionCount", [self.payer_address, "pending"]), 16)

    def _send_and_wait(self, permit: PaymentPermit, data: str, on_transaction, may_send) -> PaymentSubmission:
        to = self.guard_address
        try:
            estimated = int(self._rpc("eth_estimateGas", [{"from": self.payer_address, "to": to, "data": data}]), 16)
            gas = estimated * 2
        except LocalPaymentError:
            # Estimating a call that we expect to succeed should not fail; if it does, the
            # call is attempted with a generous limit and any revert is reported honestly.
            gas = 500_000
        transaction = {
            "to": to,
            "data": data,
            "value": 0,
            "chainId": self.network.chain_id,
            "nonce": self._nonce(),
            "gas": gas,
            **self._fee_fields(),
        }
        signed = self._account.sign_transaction(transaction)
        raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
        # Asked last: nothing may run between this look at the stop switch and the sending.
        if may_send and not may_send():
            return PaymentSubmission(PaymentStatus.NOT_FOUND, failure_code=PAYMENTS_STOPPED)
        try:
            tx_hash = str(self._rpc("eth_sendRawTransaction", ["0x" + raw.hex()]))
        except LocalPaymentError as exc:
            # A node or a proxy in front of it can pass the transaction on and still answer with an error. If it was
            # really refused, the permit stays unused, and the next look sends it again or closes it after its expiry.
            raise LocalPaymentError(str(exc), uncertain=True, code=exc.code) from exc
        # Persist the hash before waiting: a crash from here on is recoverable, and a second
        # submission is never the answer.
        if on_transaction is not None:
            on_transaction("guard", tx_hash)
        try:
            return self._outcome(permit, tx_hash)
        except LocalPaymentError as exc:
            # The transaction is out. A node that cannot be read now says nothing about it.
            raise LocalPaymentError(str(exc), uncertain=True, code=exc.code) from exc

    def _status_from_receipt(self, tx_hash: str) -> PaymentSubmission:
        receipt = self._wait_receipt(tx_hash)
        if receipt is None:
            return PaymentSubmission(PaymentStatus.UNCERTAIN, tx_hash, failure_code="RECEIPT_NOT_OBSERVED")
        if int(receipt.get("status", "0x0"), 16) != 1:
            return PaymentSubmission(PaymentStatus.FAILED, tx_hash, failure_code="TRANSACTION_REVERTED")
        gas_used = receipt.get("gasUsed")
        price = receipt.get("effectiveGasPrice") or receipt.get("gasPrice") or self._price_from_transaction(tx_hash)
        # A node that leaves one of them out has not said what the payment cost. A zero would be booked as the real fee.
        fee_units = self._fee_units(int(gas_used, 16) * int(price, 16)) if gas_used and price else None
        return PaymentSubmission(PaymentStatus.CONFIRMED, tx_hash, fee_units=fee_units)

    def _price_from_transaction(self, tx_hash: str) -> str | None:
        """The price paid, for a node whose receipt leaves it out. Only a mined transaction names it.

        Before that, the same field holds the most the sender would pay.
        """
        try:
            transaction = self._rpc("eth_getTransactionByHash", [tx_hash])
        except LocalPaymentError:
            return None  # The payment is confirmed either way. The fee is asked for again later.
        return transaction.get("gasPrice") if transaction and transaction.get("blockNumber") else None

    @staticmethod
    def _fee_units(wei: int) -> int:
        """Native gas cost (18-decimal USDC) as 6-decimal USDC units, rounded up.

        Arc charges gas in the same USDC balance the token holds, so the native interface reports
        18 decimals and the ERC-20 reports 6. One micro-USDC is therefore 10**12 wei, and dividing
        by the ERC-20 scale as well would report whole USDC instead: a 3,488 micro-USDC fee became
        "1", which is what a live Arc Testnet payment exposed. Rounding up can only overstate our
        own cost, and it never reduces the supplier's amount.
        """
        if wei <= 0:
            return 0
        return -(-wei // 10**12)

    def _wait_receipt(self, tx_hash: str) -> dict | None:
        deadline = time.monotonic() + self.receipt_timeout
        while time.monotonic() < deadline:
            try:
                receipt = self._rpc("eth_getTransactionReceipt", [tx_hash])
            except LocalPaymentError:
                receipt = None  # One refused or lost read is not an answer. It is asked again until the time is up.
            if receipt:
                return receipt
            time.sleep(0.5)
        return None

    def _find_payment_transaction(self, permit: PaymentPermit) -> str | None:
        """The transaction that paid this permit, from the contract's log.

        The newest blocks are searched first. The contract refuses a permit after its expiry, so if the payment is not
        there, it is in the blocks before that moment, however long ago that was.
        """
        latest = int(self._rpc("eth_blockNumber", []), 16)
        return self._search_payment(permit, latest) or self._search_payment(
            permit, self._block_at(permit.expiry, latest)
        )

    def _search_payment(self, permit: PaymentPermit, last: int) -> str | None:
        oldest = max(0, last - self.lookback)
        while last >= oldest:
            first = max(oldest, last - LOG_CHUNK_BLOCKS + 1)
            logs = self._rpc(
                "eth_getLogs",
                [
                    {
                        "address": permit.guard_address,
                        "topics": [PAYMENT_EXECUTED_TOPIC, "0x" + permit.payment_id.removeprefix("0x")],
                        "fromBlock": hex(first),
                        "toBlock": hex(last),
                    }
                ],
            )
            if logs:
                return str(logs[0]["transactionHash"])
            last = first - 1
        return None

    def _block_at(self, moment: int, latest: int) -> int:
        """The first block at or after this time, or the latest one. Takes about 27 requests."""
        first, last = 0, latest
        while first < last:
            middle = (first + last) // 2
            block = self._rpc("eth_getBlockByNumber", [hex(middle), False]) or {}
            if int(block.get("timestamp", "0x0"), 16) < moment:
                first = middle + 1
            else:
                last = middle
        return first
