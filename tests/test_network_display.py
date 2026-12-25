"""What the API, the settlement log, the dossier and the console say about the network.

Explorer links and network names come from the chain id the payment's permit was signed for, so a
testnet record keeps its testnet link on a deployment that has since moved to mainnet.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from arc_payables.api import create_app
from arc_payables.domain import explorer_tx_url, network_label
from arc_payables.settings import Settings

NODE = shutil.which("node")
WEB = Path(__file__).resolve().parents[1] / "src" / "arc_payables" / "web"
TX = "0x" + "ab" * 32


def test_explorer_links_and_labels_follow_the_permit_chain():
    assert explorer_tx_url(5_042, TX) == f"https://explorer.arc.io/tx/{TX}"
    assert explorer_tx_url(5_042_002, TX) == f"https://testnet.arcscan.app/tx/{TX}"
    assert explorer_tx_url(1, TX) is None
    assert explorer_tx_url(5_042, None) is None
    assert network_label(5_042) == "Arc mainnet"
    assert network_label(77) == "chain 77"


def _mainnet_client(tmp_path):
    """A mainnet deployment behind its required individual identity, signed in as a reader."""
    from urllib.parse import urlencode

    from mainnet_settings import MAINNET
    from oidc_fixture import FakeOIDC

    provider = FakeOIDC()
    settings = Settings(
        _env_file=None,
        database_path=tmp_path / "db.sqlite3",
        payment_provider="local",
        **{
            **MAINNET,
            "oidc_issuer": provider.issuer,
            "oidc_client_id": provider.client_id,
            "oidc_redirect_uri": "https://console.example/auth/callback",
            "oidc_subject_roles": {"reader": ("reader",)},
        },
    )
    client = TestClient(
        create_app(settings=settings, oidc_client=provider.client()), base_url="https://console.example"
    )
    start = client.get("/auth/login", follow_redirects=False)
    code, state = provider.code_for(start.headers["location"], "reader")
    assert (
        client.get("/auth/callback?" + urlencode({"code": code, "state": state}), follow_redirects=False).status_code
        == 303
    )
    return client


def test_setup_and_ready_report_mainnet(tmp_path):
    client = _mainnet_client(tmp_path)

    deployment = client.get("/setup").json()["deployment"]
    ready = client.get("/ready").json()

    assert deployment["network"] == "mainnet"
    assert deployment["network_label"] == "Arc mainnet"
    assert deployment["mode"] == "mainnet"
    detail = ready.get("detail", ready)
    assert detail["chain_id"] == 5_042


def _console(source_names: tuple[str, ...], cases: str) -> str:
    source = (WEB / "app.js").read_text()
    functions = ""
    for name in source_names:
        match = re.search(rf"export function {name}\(.*?\n\}}\n", source, re.S)
        assert match, f"{name} not found in app.js"
        functions += match.group().replace("export ", "", 1)
    return "import assert from 'node:assert/strict';\n" + functions + cases


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_the_console_names_mainnet_in_the_label_and_the_payment_dialog(tmp_path):
    script = tmp_path / "network.mjs"
    script.write_text(
        _console(
            ("deploymentLabel", "paymentDialogText"),
            """
const mainnet = {mode: 'mainnet', network: 'mainnet', payment_provider: 'circle', accounting_provider: 'frappe'};
const mixedMainnet = {mode: 'mixed', network: 'mainnet', payment_provider: 'local', accounting_provider: 'mock'};
const testnet = {mode: 'testnet', network: 'testnet', payment_provider: 'circle', accounting_provider: 'frappe'};
const demo = {mode: 'demo', network: 'testnet', payment_provider: 'mock', accounting_provider: 'mock'};
assert.match(deploymentLabel(mainnet), /Arc mainnet/);
assert.match(deploymentLabel(mixedMainnet), /Arc mainnet/);
for (const d of [mainnet, mixedMainnet]) {
  const text = paymentDialogText(d);
  assert.match(text.title, /mainnet/); assert.match(text.warning, /real USDC on Arc mainnet/); assert.match(text.button, /mainnet/);
}
assert.match(paymentDialogText(testnet).warning, /Arc Testnet/);
assert.match(paymentDialogText(demo).title, /simulated/);
""",
        )
    )
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_the_settlement_log_links_each_payment_to_its_own_network(runtime):
    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)
    payment = runtime["store"].get_payment(invoice_id)
    payment["permit"]["guard_address"] = "0x" + "33" * 20  # A real contract, so this is no simulated payment.
    from arc_payables.audit_log import list_payments, payment_report

    for chain_id, explorer in ((5_042, "https://explorer.arc.io"), (5_042_002, "https://testnet.arcscan.app")):
        runtime["store"].update_payment(
            invoice_id, {"permit": {**payment["permit"], "chain_id": chain_id}}, payment["state"], "TEST_SETUP"
        )
        row = list_payments(runtime["workflow"])["payments"][0]
        report = payment_report(runtime["workflow"], invoice_id)
        assert row["explorer_url"].startswith(explorer)
        assert report["settlement"]["explorer_url"].startswith(explorer)


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_the_console_pays_through_a_plugin_connector_and_names_it(tmp_path):
    source = (WEB / "app.js").read_text()
    match = re.search(r"export async function deploymentContext\(.*?\n\}\n", source, re.S)
    assert match, "deploymentContext not found"
    script = tmp_path / "plugin.mjs"
    script.write_text(
        _console(("ledgerLabel",), "")
        + """
class ApiError extends Error { constructor(status, body) { super(body.message); this.body = body; } }
let setup;
async function api() { return setup; }
"""
        + match.group().replace("export ", "", 1)
        + """
setup = {deployment: {payment_provider: 'circle', accounting_provider: 'xero', network: 'testnet'}};
const deployment = await deploymentContext();
assert.equal(deployment.accounting_provider, 'xero');
assert.match(ledgerLabel(deployment), /xero/);
assert.match(ledgerLabel({accounting_provider: 'frappe'}), /ERPNext/);
assert.equal(ledgerLabel({accounting_provider: 'mock'}), 'Simulated');
setup = {deployment: {payment_provider: 'circle', accounting_provider: ''}};
await assert.rejects(deploymentContext());
"""
    )
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
