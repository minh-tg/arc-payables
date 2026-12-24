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


def _mainnet() -> dict:
    from mainnet_settings import MAINNET

    return dict(MAINNET)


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
        _settings(**{**_mainnet(), "arc_mainnet_acknowledge_unaudited_guard": False}, payment_provider="local")
    assert ACK in str(refused.value)


def test_mainnet_with_the_acknowledgement_uses_mainnet_defaults_and_keeps_explicit_urls():
    settings = _settings(**_mainnet(), payment_provider="local", circle_rpc_url="https://rpc.drpc.mainnet.arc.io")
    assert settings.network is ARC_MAINNET
    assert settings.local_payment_rpc_url == "https://rpc.mainnet.arc.io"
    assert settings.circle_rpc_url == "https://rpc.drpc.mainnet.arc.io"


def test_mainnet_never_runs_with_simulated_payments():
    with pytest.raises(ValidationError) as refused:
        _settings(**_mainnet())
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

    settings = _settings(**_mainnet(), payment_provider="local", database_path=tmp_path / "db.sqlite3")
    with caplog.at_level(logging.WARNING, logger="arc_payables"):
        build_workflow(settings)
    assert any(
        "Arc mainnet" in record.getMessage() and "not been audited" in record.getMessage() for record in caplog.records
    )


SECRET_KEY = "0x" + "aaaabbbbccccddddeeeeffff" * 2 + "0123456789abcdef"


@pytest.mark.parametrize(
    "extra",
    [
        {"PAYMENT_PROVIDER": "local", "LOCAL_PAYMENT_PRIVATE_KEY": SECRET_KEY},
        {"PAYMENT_PROVIDER": "circle", "CIRCLE_ENTITY_SECRET": "ab" * 16, "PERMIT_SIGNING_PRIVATE_KEY": SECRET_KEY},
    ],
)
def test_a_refused_start_never_prints_a_settings_value(monkeypatch, extra):
    """Pydantic's error echoes the input mapping; a startup log must not carry a key."""
    for name in list(__import__("os").environ):
        if name.startswith(("ARC_", "PAYMENT_", "LOCAL_PAYMENT_", "CIRCLE_", "PERMIT_", "AUTH_")):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ARC_NETWORK", "mainnet")
    for name, value in extra.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(__import__("tempfile").mkdtemp())
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError) as refused:
            get_settings()
    finally:
        get_settings.cache_clear()
    message = str(refused.value)
    assert ACK in message
    assert "input_value" not in message
    assert SECRET_KEY[-12:] not in message and "ab" * 16 not in message


@pytest.mark.parametrize("auth_mode", ["testnet_tokens", "demo"])
def test_mainnet_refuses_shared_or_demo_credentials(auth_mode):
    """Shared tokens let anyone holding them pay real USDC, and no approval names a person."""
    from mainnet_settings import MAINNET

    with pytest.raises(ValidationError) as refused:
        _settings(
            **{**MAINNET, "auth_mode": auth_mode, "api_key": "k", "approval_token": "t"}, payment_provider="local"
        )
    assert "AUTH_MODE=oidc" in str(refused.value)


def test_mainnet_starts_with_individual_identity():
    from mainnet_settings import MAINNET

    assert _settings(**MAINNET, payment_provider="local").network is ARC_MAINNET


def test_mainnet_refuses_simulated_accounting():
    """Real USDC must not be paid against supplier records that live only in local fixtures."""
    from mainnet_settings import MAINNET

    with pytest.raises(ValidationError) as refused:
        _settings(**{**MAINNET, "accounting_provider": "mock"}, payment_provider="local")
    assert "ACCOUNTING_PROVIDER" in str(refused.value)


def test_mainnet_refuses_a_simulated_sanctions_check():
    from mainnet_settings import MAINNET

    with pytest.raises(ValidationError, match="ARC_NETWORK=mainnet needs a real sanctions check"):
        _settings(**{**MAINNET, "screening_provider": "fixture"}, payment_provider="local")
    # Without a provider every invoice goes to a person, so that is allowed.
    assert _settings(**{**MAINNET, "screening_provider": "unavailable"}, payment_provider="local")
