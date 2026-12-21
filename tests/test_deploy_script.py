"""The guard deploy script, run for real with forge against a local chain.

The policy signer can be given as an address, so a key held on a hardware token never has to be
exported to deploy the guard that trusts it. Run on both Arc chain ids.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from eth_account import Account

from arc_payables.fake_circle import AnvilChain

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(not (shutil.which("forge") and shutil.which("anvil")), reason="Foundry is required")

POLICY = Account.from_key("0x" + "51" * 32)
PAUSER = Account.from_key("0x" + "52" * 32)


def _deploy(chain: AnvilChain, **env) -> subprocess.CompletedProcess:
    values = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", "/tmp"),
        "DEPLOYER_PRIVATE_KEY": "0x" + bytes(chain.deployer.key).hex(),
        "PAYMENT_GUARD_PER_PAYMENT_CAP": "50000000",
        "PAYMENT_GUARD_EPOCH_CAP": "200000000",
        "PAYMENT_GUARD_RECIPIENT_EPOCH_CAP": "100000000",
        "PAYMENT_GUARD_EPOCH_LENGTH_SECONDS": "86400",
        "PAYMENT_GUARD_PAUSER": PAUSER.address,
        **env,
    }
    return subprocess.run(
        [
            "forge",
            "script",
            "script/DeployPaymentGuard.s.sol:DeployPaymentGuard",
            "--rpc-url",
            chain.url,
            "--broadcast",
        ],
        cwd=ROOT,
        env=values,
        capture_output=True,
        text=True,
        timeout=180,
    )


def _deployed_signer(chain: AnvilChain, output: str) -> str:
    address = re.search(r"guard: contract PaymentGuard (0x[0-9a-fA-F]{40})", output)
    assert address, output
    word = chain.rpc("eth_call", [{"to": address.group(1), "data": "0x" + "38eab6b9"}, "latest"])
    return "0x" + word[-40:]


@pytest.mark.parametrize("chain_id", [5_042, 5_042_002])
def test_the_guard_deploys_from_a_policy_signer_address_alone(chain_id):
    with AnvilChain(chain_id=chain_id) as chain:
        result = _deploy(chain, PERMIT_SIGNING_ADDRESS=POLICY.address)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _deployed_signer(chain, result.stdout).lower() == POLICY.address.lower()


def test_the_guard_still_deploys_from_a_policy_key():
    with AnvilChain() as chain:
        result = _deploy(chain, PERMIT_SIGNING_PRIVATE_KEY="0x" + bytes(POLICY.key).hex())
        assert result.returncode == 0, result.stdout + result.stderr
        assert _deployed_signer(chain, result.stdout).lower() == POLICY.address.lower()
