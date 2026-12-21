"""A database belongs to one Arc network.

Switching ARC_NETWORK on a database that holds payments for the other chain would inspect and
resend those permits against the wrong node and guard, close them on false evidence, and leave
reconciliation failing for good. The first start records the network; a later start on the other
network is refused with a pointer to a separate DATABASE_PATH.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest
from mainnet_settings import MAINNET

from arc_payables.runtime import build_workflow
from arc_payables.settings import Settings
from arc_payables.store import NetworkMismatch, SQLiteEvidenceStore


def _testnet(db):
    return Settings(_env_file=None, database_path=db)


def _mainnet(db):
    return Settings(_env_file=None, database_path=db, payment_provider="local", **MAINNET)


def test_a_fresh_database_takes_the_configured_network(tmp_path):
    db = tmp_path / "fresh.sqlite3"
    build_workflow(_mainnet(db))

    assert SQLiteEvidenceStore(db).bound_network() == "mainnet"
    build_workflow(_mainnet(db))  # the same network starts again


def test_a_testnet_database_refuses_to_start_on_mainnet(tmp_path):
    db = tmp_path / "testnet.sqlite3"
    build_workflow(_testnet(db))

    with pytest.raises(NetworkMismatch, match="DATABASE_PATH"):
        build_workflow(_mainnet(db))


def test_a_database_from_before_the_binding_is_judged_by_its_payments(tmp_path, runtime):
    """An existing database has no recorded network; its own permits say which chain it served."""
    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)
    db = runtime["store"].path
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("DELETE FROM deployment_settings")

    with pytest.raises(NetworkMismatch, match="Arc Testnet"):
        build_workflow(_mainnet(db))
    build_workflow(_testnet(db))
    assert SQLiteEvidenceStore(db).bound_network() == "testnet"


def test_an_unbound_database_with_any_records_is_a_testnet_database(tmp_path, runtime):
    """Mainnet did not exist before the binding, so existing records were made on testnet.

    Approvals and evaluations carry no chain id, and a testnet approval must never gate a mainnet
    payment, so records alone are enough to refuse mainnet.
    """
    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)  # a decision, no payment
    db = runtime["store"].path
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("DELETE FROM deployment_settings")

    with pytest.raises(NetworkMismatch, match="Arc Testnet"):
        build_workflow(_mainnet(db))


def test_checking_the_network_never_records_a_binding(tmp_path):
    db = tmp_path / "fresh.sqlite3"
    store = SQLiteEvidenceStore(db)
    store.initialize()

    store.check_network("mainnet", 5_042, "Arc mainnet")

    assert store.bound_network() is None
    build_workflow(_testnet(db))  # still free to start on testnet
    with pytest.raises(NetworkMismatch):
        store.check_network("mainnet", 5_042, "Arc mainnet")
