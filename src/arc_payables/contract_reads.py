"""What the payment contract would allow right now, read from the chain. Used by both payment providers.

None of this replaces the contract. It is the authority and refuses on its own. Asking first saves the network fee and
gives the reason in words.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from eth_abi.exceptions import DecodingError

from .domain import PaymentPermit
from .evm import decode_bool, decode_uint256, encode_used, selector

PAUSED = "GUARD_PAUSED"
ABOVE_PAYMENT_LIMIT = "GUARD_PER_PAYMENT_CAP_EXCEEDED"
ABOVE_PERIOD_LIMIT = "GUARD_EPOCH_BUDGET_EXCEEDED"
#: What reading can raise. Both providers' own errors are RuntimeErrors. An address without a contract answers with
#: nothing, which is a DecodingError.
UNREADABLE = (RuntimeError, ValueError, TypeError, DecodingError)


class PaymentContractReads:
    """For a provider that has `guard_address`, `_eth_call` and `_rpc`."""

    guard_address: str
    _caps: dict[str, int] | None = None

    def _eth_call(self, to: str, data: str) -> str:
        raise NotImplementedError

    def _rpc(self, method: str, params: list) -> Any:
        raise NotImplementedError

    def _read_uint(self, signature: str) -> int:
        return decode_uint256(self._eth_call(self.guard_address, "0x" + selector(signature).hex()))

    def _guard_paused(self) -> bool:
        return decode_bool(self._eth_call(self.guard_address, "0x" + selector("paused()").hex()))

    def _guard_used(self, payment_id: str, guard: str | None = None) -> bool:
        return decode_bool(self._eth_call(guard or self.guard_address, encode_used(payment_id)))

    def _contract_caps(self) -> dict[str, int]:
        """The limits were fixed when the contract was deployed, so they are read once."""
        if self._caps is None:
            self._caps = {
                "per_payment_cap": self._read_uint("perPaymentCap()"),
                "epoch_cap": self._read_uint("epochCap()"),
                "recipient_epoch_cap": self._read_uint("recipientEpochCap()"),
                "epoch_length": self._read_uint("epochLength()"),
            }
        return self._caps

    def guard_limits(self) -> dict[str, int] | None:
        """The contract's limits and whether it is paused; None if it cannot be read."""
        try:
            return {**self._contract_caps(), "paused": 1 if self._guard_paused() else 0}
        except UNREADABLE:
            return None

    def settled_at(self, transaction_hash: str) -> datetime | None:
        """The time of the block this transaction is in; None if it cannot be read."""
        try:
            receipt = self._rpc("eth_getTransactionReceipt", [transaction_hash]) or {}
            block = self._rpc("eth_getBlockByNumber", [receipt["blockNumber"], False]) or {}
            return datetime.fromtimestamp(int(block["timestamp"], 16), UTC)
        except (*UNREADABLE, LookupError, OverflowError, OSError):
            return None

    def guard_epoch_spent(self) -> int | None:
        """USDC units the contract has counted in the current period; None if it cannot be read."""
        try:
            epoch = decode_uint256(self._eth_call(self.guard_address, _call("epochAt(uint256)", int(time.time()))))
            return decode_uint256(self._eth_call(self.guard_address, _call("epochSpent(uint64)", epoch)))
        except UNREADABLE:
            return None

    def remaining_budget(self, recipient: str) -> int | None:
        """USDC units that can still go to this supplier in this period; None if it cannot be read."""
        try:
            data = _call("remainingEpochBudget(address)", int(recipient, 16))
            return decode_uint256(self._eth_call(self.guard_address, data))
        except UNREADABLE:
            return None

    def _refusal(self, recipient: str, units: int, seen: dict[str, Any]) -> str | None:
        if "paused" not in seen:
            seen["paused"] = self._guard_paused()
        if seen["paused"]:
            return PAUSED
        caps = self._contract_caps()
        # One payment can never be larger than either of these, however long it waits.
        if any(cap and units > cap for cap in (caps["per_payment_cap"], caps["recipient_epoch_cap"])):
            return ABOVE_PAYMENT_LIMIT
        if recipient not in seen:
            seen[recipient] = self.remaining_budget(recipient)
        remaining = seen[recipient]
        return ABOVE_PERIOD_LIMIT if remaining is not None and units > remaining else None

    def contract_refusal(self, recipient: str, units: int, seen: dict[str, Any] | None = None) -> str | None:
        """Why the contract would refuse this amount now, asked before anything is authorized.

        None also if it cannot be read: the provider checks again right before it sends, and does not send blindly.
        For many bills at once, pass the same `seen`: the pause and each supplier's rest are then read only once.
        """
        seen = {} if seen is None else seen
        if seen.get("unreadable"):
            return None
        try:
            return self._refusal(recipient, units, seen)
        except UNREADABLE:
            seen["unreadable"] = True
            return None

    def contract_paused(self) -> bool:
        """Whether the contract is known to be paused."""
        try:
            return self._guard_paused()
        except UNREADABLE:
            return False

    def guard_precondition_failure(self, permit: PaymentPermit) -> str | None:
        """Why the contract would refuse this permit now, or None. Raises if it cannot be read."""
        latest = self._rpc("eth_getBlockByNumber", ["latest", False]) or {}
        if int(latest.get("timestamp", "0x0"), 16) >= permit.expiry:
            return "PERMIT_EXPIRED"
        return self._refusal(permit.recipient, permit.amount_units, {})


def _call(signature: str, argument: int) -> str:
    """Call data for a function with one number or address."""
    return "0x" + selector(signature).hex() + f"{argument:064x}"
