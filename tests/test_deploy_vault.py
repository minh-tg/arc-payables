"""The deploy script of the payment contract, run with forge against a local chain. The contract starts empty."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from eth_account import Account
from eth_utils import keccak

from arc_payables.fake_circle import DEFAULT_WALLET_KEY, AnvilChain

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not (shutil.which("forge") and shutil.which("anvil")), reason="Foundry is required")

SIGNER, PAUSER, TREASURER, WALLET = (Account.from_key("0x" + digits * 32) for digits in ("51", "52", "53", "54"))
DEPLOYER = Account.from_key(DEFAULT_WALLET_KEY).address
LIMITS = {
    "PER_PAYMENT_CAP": ("perPaymentCap()", 50_000_000),
    "EPOCH_CAP": ("epochCap()", 200_000_000),
    "RECIPIENT_EPOCH_CAP": ("recipientEpochCap()", 100_000_000),
    "EPOCH_LENGTH_SECONDS": ("epochLength()", 86_400),
}


@pytest.fixture(scope="module", params=[5_042, 5_042_002])
def chain(request):
    with AnvilChain(chain_id=request.param) as running:
        yield running


def _deploy(chain: AnvilChain, **env: str) -> subprocess.CompletedProcess:
    values = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", "/tmp"),
        "DEPLOYER_PRIVATE_KEY": "0x" + bytes(chain.deployer.key).hex(),
        "PERMIT_SIGNING_ADDRESS": SIGNER.address,
        "PAYMENT_VAULT_PER_PAYMENT_CAP": "50000000",
        "PAYMENT_VAULT_EPOCH_CAP": "200000000",
        "PAYMENT_VAULT_RECIPIENT_EPOCH_CAP": "100000000",
        "PAYMENT_VAULT_EPOCH_LENGTH_SECONDS": "86400",
        "PAYMENT_VAULT_PAUSER": PAUSER.address,
        "PAYMENT_VAULT_TREASURER": TREASURER.address,
        "PAYMENT_VAULT_PAYING_WALLET": WALLET.address,
        **env,
    }
    script = "script/DeployPaymentVault.s.sol:DeployPaymentVault"
    return subprocess.run(
        ["forge", "script", script, "--rpc-url", chain.url, "--broadcast"],
        cwd=ROOT,
        env={name: value for name, value in values.items() if value},
        capture_output=True,
        text=True,
        timeout=180,
    )


def test_the_deployed_contract_has_the_named_roles_and_limits(chain):
    result = _deploy(chain)
    assert result.returncode == 0, result.stdout + result.stderr
    found = re.search(r"vault: contract PaymentVault (0x[0-9a-fA-F]{40})", result.stdout)
    assert found, result.stdout

    def read(signature: str) -> int:
        data = "0x" + keccak(text=signature)[:4].hex()
        return int(chain.rpc("eth_call", [{"to": found.group(1), "data": data}, "latest"]), 16)

    assert {name: read(signature) for name, (signature, _) in LIMITS.items()} == {
        name: value for name, (_, value) in LIMITS.items()
    }
    assert read("policySigner()") == int(SIGNER.address, 16)
    assert read("pauser()") == int(PAUSER.address, 16)
    assert read("treasurer()") == int(TREASURER.address, 16)
    assert read("paymentToken()") == int("0x3600000000000000000000000000000000000000", 16)
    assert read("paused()") == 0


def test_the_signer_can_be_given_as_a_key(chain):
    key = "0x" + bytes(SIGNER.key).hex()
    result = _deploy(chain, PERMIT_SIGNING_ADDRESS="", PERMIT_SIGNING_PRIVATE_KEY=key)
    assert result.returncode == 0, result.stdout + result.stderr
    found = re.search(r"vault: contract PaymentVault (0x[0-9a-fA-F]{40})", result.stdout)
    data = "0x" + keccak(text="policySigner()")[:4].hex()
    assert int(chain.rpc("eth_call", [{"to": found.group(1), "data": data}, "latest"]), 16) == int(SIGNER.address, 16)


@pytest.mark.parametrize(
    ("changed", "reason"),
    [
        ({"PAYMENT_VAULT_TREASURER": WALLET.address}, "the treasurer and the paying wallet must differ"),
        ({"PAYMENT_VAULT_TREASURER": SIGNER.address}, "the treasurer and the policy signer must differ"),
        ({"PAYMENT_VAULT_TREASURER": PAUSER.address}, "the treasurer and the pauser must differ"),
        ({"PAYMENT_VAULT_TREASURER": DEPLOYER}, "the treasurer and the deployer must differ"),
        ({"PAYMENT_VAULT_PAYING_WALLET": SIGNER.address}, "the paying wallet and the policy signer must differ"),
        ({"PAYMENT_VAULT_PAYING_WALLET": PAUSER.address}, "the paying wallet and the pauser must differ"),
        ({"PAYMENT_VAULT_PAUSER": SIGNER.address}, "the pauser and the policy signer must differ"),
        ({"PAYMENT_VAULT_TREASURER": ""}, "PAYMENT_VAULT_TREASURER"),
        ({"PAYMENT_VAULT_PAYING_WALLET": ""}, "PAYMENT_VAULT_PAYING_WALLET"),
        ({"PAYMENT_VAULT_RECIPIENT_EPOCH_CAP": "0"}, "PAYMENT_VAULT_RECIPIENT_EPOCH_CAP must be a stated budget"),
        ({"PAYMENT_VAULT_EPOCH_CAP": "49999999"}, "epoch cap must cover at least one payment"),
        ({"PAYMENT_VAULT_EPOCH_LENGTH_SECONDS": "3599"}, "epoch must be at least an hour"),
    ],
)
def test_the_script_refuses_roles_and_limits_that_protect_nothing(chain, changed, reason):
    result = _deploy(chain, **changed)
    assert result.returncode != 0
    assert reason in result.stdout + result.stderr
