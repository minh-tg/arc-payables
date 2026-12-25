#!/usr/bin/env python3
"""Break every rule of PaymentVault, one at a time, and expect the tests to notice. Works on copies only."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VAULT = "src/PaymentVault.sol"
TESTS = ("test/PaymentVault.t.sol", "test/PaymentVault.invariant.t.sol")

# Each entry: what breaks, the exact code, and what replaces it.
MUTATIONS = [
    ("a zero token at deployment", "token == address(0) || signer == address(0)", "signer == address(0)"),
    ("a zero signer at deployment", "signer == address(0) || pauser_", "pauser_"),
    ("a zero pauser at deployment", "pauser_ == address(0) || treasurer_", "treasurer_"),
    ("a zero treasurer at deployment", " || treasurer_ == address(0)", ""),
    ("the signer is the pauser", "signer == pauser_ || ", ""),
    ("the signer is the treasurer", "signer == treasurer_ || ", ""),
    ("the pauser is the treasurer", " || pauser_ == treasurer_", ""),
    ("no limit per payment", "perPaymentCap_ == 0 || ", ""),
    ("no limit per supplier", "recipientEpochCap_ == 0 || ", ""),
    ("a budget that restarts too fast", " || epochLength_ < MIN_EPOCH_LENGTH", " || epochLength_ == 0"),
    ("a payment limit above the budget", "perPaymentCap_ > epochCap_ || ", ""),
    ("a supplier limit above the budget", " || recipientEpochCap_ > epochCap_", ""),
    ("mainnet refused", "block.chainid != ARC_MAINNET_CHAIN_ID && ", ""),
    ("the chain missing from the signature", "block.chainid, address(this)", "uint256(1), address(this)"),
    ("the contract missing from the signature", "block.chainid, address(this)", "block.chainid, address(1)"),
    ("anyone can pause", "if (msg.sender != pauser) revert NotPauser();", ""),
    ("pausing twice", "if (paused) revert AlreadyPaused();", ""),
    ("the pauser can start again", "NotTreasurer();\n        if (!paused)", None),
    ("starting twice", "if (!paused) revert NotPaused();", ""),
    ("anyone can withdraw", "NotTreasurer();\n        if (amount", None),
    ("a withdrawal of nothing", "if (amount == 0) revert InvalidAmount();", ""),
    ("a withdrawal to someone else", "_transferExact(msg.sender, amount);", "_transferExact(pauser, amount);"),
    ("paying while paused", "if (paused) revert Paused();", ""),
    ("anyone can submit a permit", "if (permit.payer != msg.sender) revert InvalidPayer();", ""),
    ("another token", "if (permit.token != paymentToken) revert InvalidToken();", ""),
    ("paying the zero address", "permit.recipient == address(0) || ", ""),
    ("paying itself", " || permit.recipient == address(this)", ""),
    ("a payment of nothing", "permit.amount == 0 || ", ""),
    ("a payment without an id", "permit.paymentId == bytes32(0) || ", ""),
    ("a payment without evidence", " || permit.evidenceHash == bytes32(0)", ""),
    ("an expired permit", "if (block.timestamp >= permit.expiry) revert ExpiredPermit();", ""),
    ("a permit in its last second", "block.timestamp >= permit.expiry", "block.timestamp > permit.expiry"),
    ("paying twice", "if (used[permit.paymentId]) revert PaymentAlreadyUsed();", ""),
    ("the wrong signer", "if (_recover(hashPermit(permit), signature) != policySigner) revert InvalidSignature();", ""),
    ("a payment above its limit", "permit.amount > perPaymentCap", "permit.amount > uint256(perPaymentCap) + 1"),
    ("a day above its budget", "epochTotal > epochCap", "epochTotal > uint256(epochCap) + 1"),
    ("a supplier above its budget", "recipientTotal > recipientEpochCap", "recipientTotal > uint256(recipientEpochCap) + 1"),
    ("the daily total not saved", "epochSpent[epoch] = epochTotal;\n        r", "r"),
    ("the supplier total not saved", "recipientEpochSpent[epoch][permit.recipient] = recipientTotal;", ""),
    ("the payment id not saved", "used[permit.paymentId] = true;", ""),
    (
        "the payment id saved after the transfer",
        "used[permit.paymentId] = true;\n        _transferExact(permit.recipient, permit.amount);",
        "_transferExact(permit.recipient, permit.amount);\n        used[permit.paymentId] = true;",
    ),
    ("a transfer that answers no", "revert TokenTransferFailed();", "{}"),
    ("a signature of another length", "if (signature.length != 65) revert InvalidSignature();", ""),
    ("the second form of a signature", "uint256(s) > SECP256K1N_HALF || ", ""),
    ("the remaining budget ignores the supplier", "return recipientRemaining < remaining ? recipientRemaining : remaining;", "return remaining;"),
    ("the remaining budget ignores the total", "return recipientRemaining < remaining ? recipientRemaining : remaining;", "return recipientRemaining;"),
    *[(f"{name} not signed", f"                permit.{name},\n", f"                {empty},\n") for name, empty in (
        ("payer", "address(0)"), ("token", "address(0)"), ("recipient", "address(0)"), ("amount", "uint256(0)"),
        ("evidenceHash", "bytes32(0)"), ("paymentId", "bytes32(0)"),
    )],
    ("expiry not signed", "                permit.expiry\n", "                uint64(0)\n"),
]  # fmt: skip


def broken(source: str, old: str, new: str | None) -> str:
    if new is None:
        # Two functions share the same line, so the code after it tells them apart.
        check = "if (msg.sender != treasurer) revert "
        old, new = check + old, old.split("\n", 1)[1]
    if source.count(old) != 1:
        raise RuntimeError(f"The code to break must be there exactly once: {old!r}")
    return source.replace(old, new)


def run_tests(source: str) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="arc-vault-mutation-") as temporary:
        project = Path(temporary)
        for relative in ("foundry.toml", *TESTS):
            (project / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / relative, project / relative)
        (project / VAULT).parent.mkdir(parents=True, exist_ok=True)
        (project / VAULT).write_text(source)
        result = subprocess.run(
            ["forge", "test", "--root", str(project), "--fuzz-seed", "0x42"],
            cwd=project,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=300,
            check=False,
        )
    return result.returncode == 0, result.stdout


def main() -> None:
    source = (ROOT / VAULT).read_text()
    passed, output = run_tests(source)
    if not passed:
        raise SystemExit(f"The tests fail without any change, so nothing can be learned from breaking it:\n{output}")

    def check(mutation: tuple[str, str, str | None]) -> str | None:
        name, old, new = mutation
        passed, output = run_tests(broken(source, old, new))
        caught = sorted(set(re.findall(r"^\[FAIL[^\n]*\] (\w+)", output, re.MULTILINE)))
        # A copy that does not compile has not been tested.
        if passed or not caught:
            return f"{name}: {'no test noticed' if passed else output[-1500:]}"
        print(f"caught  {name} ({', '.join(caught[:2])})", flush=True)
        return None

    with ThreadPoolExecutor(max(1, (os.cpu_count() or 2) // 2)) as pool:
        missed = [problem for problem in pool.map(check, MUTATIONS) if problem]
    if missed:
        raise SystemExit("\n".join(["NOT caught:", *missed]))
    print(f"All {len(MUTATIONS)} broken rules were caught.")


if __name__ == "__main__":
    main()
