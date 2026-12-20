"""Which Arc network a deployment uses, and the gate in front of mainnet.

Testnet is the default. Mainnet moves real USDC through a guard contract that has not had an
external audit, so it starts only with an explicit acknowledgement, never with mock providers, and
never as the hosted demo.
"""

from __future__ import annotations

import logging

import pytest
from pydantic import ValidationError

from arc_payables.domain import ARC_MAINNET, ARC_TESTNET, arc_network, network_for_chain_id
from arc_payables.settings import Settings, get_settings

ACK = "ARC_MAINNET_ACKNOWLEDGE_UNAUDITED_GUARD"


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_testnet_is_the_default_and_fills_the_rpc_urls():
    settings = _settings()
    assert settings.network is ARC_TESTNET
    assert settings.network.chain_id == 5_042_002
    assert settings.circle_rpc_url == settings.local_payment_rpc_url == "https://rpc.testnet.arc.io"


def test_the_two_networks_are_arc_mainnet_and_testnet():
    assert (ARC_MAINNET.chain_id, ARC_MAINNET.circle_blockchain) == (5_042, "ARC")
    assert (ARC_TESTNET.chain_id, ARC_TESTNET.circle_blockchain) == (5_042_002, "ARC-TESTNET")
    assert ARC_MAINNET.usdc == ARC_TESTNET.usdc == "0x3600000000000000000000000000000000000000"
    assert arc_network("mainnet") is ARC_MAINNET
    assert network_for_chain_id(5_042) is ARC_MAINNET
    assert network_for_chain_id(1) is None


def test_mainnet_without_the_acknowledgement_refuses_to_start():
    with pytest.raises(ValidationError) as refused:
        _settings(arc_network="mainnet", payment_provider="local")
    assert ACK in str(refused.value)


def test_mainnet_with_the_acknowledgement_uses_mainnet_defaults_and_keeps_explicit_urls():
    settings = _settings(arc_network="mainnet", arc_mainnet_acknowledge_unaudited_guard=True, payment_provider="local",
                         circle_rpc_url="https://rpc.drpc.mainnet.arc.io")
    assert settings.network is ARC_MAINNET
    assert settings.local_payment_rpc_url == "https://rpc.mainnet.arc.io"
    assert settings.circle_rpc_url == "https://rpc.drpc.mainnet.arc.io"


def test_mainnet_never_runs_with_simulated_payments():
    with pytest.raises(ValidationError) as refused:
        _settings(arc_network="mainnet", arc_mainnet_acknowledge_unaudited_guard=True)
    assert "PAYMENT_PROVIDER" in str(refused.value)


def test_the_hosted_demo_refuses_mainnet(monkeypatch):
    monkeypatch.setenv("HOSTED_DEMO", "1")
    monkeypatch.setenv("ARC_NETWORK", "mainnet")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="ARC_NETWORK"):
            get_settings()
    finally:
        get_settings.cache_clear()


def test_a_mainnet_workflow_logs_a_warning(tmp_path, caplog):
    from arc_payables.runtime import build_workflow

    settings = _settings(arc_network="mainnet", arc_mainnet_acknowledge_unaudited_guard=True, payment_provider="local",
                         database_path=tmp_path / "db.sqlite3")
    with caplog.at_level(logging.WARNING, logger="arc_payables"):
        build_workflow(settings)
    assert any("Arc mainnet" in record.getMessage() and "not been audited" in record.getMessage() for record in caplog.records)
