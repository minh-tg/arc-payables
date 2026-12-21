"""Unattended payment on Arc mainnet is a separate decision from unattended payment on testnet.

WORKER_AUTOPAY alone does not pay on mainnet; WORKER_MAINNET_AUTOPAY=true must also be set. Until
then the autopay step refuses and fails, so the pass reports degraded and the operator is told.
"""

from __future__ import annotations

from mainnet_settings import MAINNET

from arc_payables import worker
from arc_payables.mock_adapters import MockAccountingConnector, MockPaymentProvider
from arc_payables.runtime import build_workflow
from arc_payables.seed import seed_demo
from arc_payables.settings import Settings
from arc_payables.store import SQLiteEvidenceStore


def _mainnet_workflow(tmp_path, **overrides):
    store = SQLiteEvidenceStore(tmp_path / "db.sqlite3")
    store.initialize()
    store.bind_network("mainnet", 5_042, "Arc mainnet")  # a mainnet database starts empty and bound
    legitimate_id, _ = seed_demo(store)
    provider = MockPaymentProvider(store)
    provider.chain_id = 5_042  # stands in for a real mainnet executor
    settings = Settings(_env_file=None, database_path=store.path, payment_provider="local", **MAINNET, **overrides)
    workflow = build_workflow(
        settings, store=store, payment_provider=provider, accounting=MockAccountingConnector(store)
    )
    workflow.evaluate(legitimate_id)
    return workflow, legitimate_id


def test_worker_autopay_alone_never_pays_on_mainnet(tmp_path):
    workflow, invoice_id = _mainnet_workflow(tmp_path)

    report = worker.run_pass(workflow, autopay=True)

    autopay = next(step for step in report.steps if step.name == "autopay")
    assert workflow.store.get_payment(invoice_id) is None
    assert "WORKER_MAINNET_AUTOPAY" in (autopay.error or "")
    assert report.outcome == "degraded"


def test_mainnet_autopay_pays_once_it_is_enabled_and_records_the_worker(tmp_path):
    workflow, invoice_id = _mainnet_workflow(tmp_path, worker_mainnet_autopay=True)

    worker.run_pass(workflow, autopay=True)

    payment = workflow.store.get_payment(invoice_id)
    assert payment["permit"]["chain_id"] == 5_042
    assert payment["authorized_by"] == {"kind": "worker_autopay"}
