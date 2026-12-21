"""Accounting connectors are found by name, so a package can add one without forking.

Connectors register in the `arc_payables.accounting_connectors` entry-point group with a factory
`create(settings, store)`. ERPNext and the mock are built in, and a plug-in cannot take their names.
"""

from __future__ import annotations

from importlib.metadata import EntryPoint

import pytest
from pydantic import ValidationError

from arc_payables import connectors
from arc_payables.frappe_adapter import FrappeAccountingConnector
from arc_payables.runtime import build_workflow
from arc_payables.settings import Settings

GROUP = "arc_payables.accounting_connectors"


@pytest.fixture
def plugins(monkeypatch):
    def install(**names):
        points = [EntryPoint(name=name, value=value, group=GROUP) for name, value in names.items()]
        monkeypatch.setattr(connectors, "_installed_entry_points", lambda: points)

    return install


def test_the_built_in_connectors_are_available():
    assert {"mock", "frappe"} <= set(connectors.available())


def test_an_unknown_connector_is_refused_with_the_installed_names():
    with pytest.raises(ValidationError) as refused:
        Settings(_env_file=None, accounting_provider="quickbooks")
    message = str(refused.value)
    assert "quickbooks" in message and "frappe" in message and "mock" in message


def test_an_installed_connector_is_selected_by_name(tmp_path, plugins):
    plugins(sampleledger="sample_connector:create")

    settings = Settings(_env_file=None, database_path=tmp_path / "db.sqlite3", accounting_provider="sampleledger")
    workflow = build_workflow(settings)

    assert workflow.accounting.name == "sampleledger"


def test_a_plugin_cannot_replace_a_built_in_connector(tmp_path, plugins):
    plugins(frappe="sample_connector:hijack_frappe")

    workflow = build_workflow(
        Settings(_env_file=None, database_path=tmp_path / "db.sqlite3", accounting_provider="frappe")
    )

    assert isinstance(workflow.accounting, FrappeAccountingConnector)


def test_the_built_ins_are_registered_as_entry_points_in_the_package():
    import tomllib
    from pathlib import Path

    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    registered = project["project"]["entry-points"][GROUP]
    assert registered == {
        "mock": "arc_payables.mock_adapters:create_accounting_connector",
        "frappe": "arc_payables.frappe_adapter:create_accounting_connector",
    }


def test_setup_describes_a_plugin_connector_by_name(tmp_path, plugins):
    from arc_payables.setup_check import inventory

    plugins(sampleledger="sample_connector:create")
    settings = Settings(_env_file=None, database_path=tmp_path / "db.sqlite3", accounting_provider="sampleledger")

    groups = {group["name"]: group for group in inventory(settings)["groups"]}

    assert "Accounting (sampleledger)" in groups


def test_the_live_check_asks_a_connector_that_can_probe(tmp_path, plugins):
    from arc_payables.setup_check import _accounting_check

    plugins(sampleledger="sample_connector:create_probed")
    settings = Settings(_env_file=None, database_path=tmp_path / "db.sqlite3", accounting_provider="sampleledger")
    workflow = build_workflow(settings)

    assert _accounting_check(workflow, settings) == {
        "name": "accounting",
        "ok": True,
        "detail": "the sample ledger answered",
    }


def _start_with_dotenv(tmp_path, monkeypatch, line: str):
    from arc_payables.settings import get_settings

    (tmp_path / ".env").write_text(line + "\n")
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()
    try:
        return get_settings()
    finally:
        get_settings.cache_clear()


def test_an_installed_connectors_own_settings_may_live_in_dotenv(tmp_path, monkeypatch, plugins):
    plugins(xero="sample_connector:create")
    settings = _start_with_dotenv(tmp_path, monkeypatch, "XERO_CLIENT_ID=abc")
    assert settings.accounting_provider == "mock"


def test_a_setting_no_installed_connector_claims_is_still_refused(tmp_path, monkeypatch, plugins):
    """The refusal of unknown names catches typos; it must survive for everything else."""
    plugins(xero="sample_connector:create")
    for line in ("QUICKBOOKS_CLIENT_ID=abc", "XEROX_CLIENT_ID=abc", "MIN_RESERVE_USD=5"):
        with pytest.raises(RuntimeError, match="Extra inputs are not permitted"):
            _start_with_dotenv(tmp_path, monkeypatch, line)


def _ready(tmp_path, plugins, factory):
    from fastapi.testclient import TestClient

    from arc_payables.api import create_app

    plugins(sampleledger=factory)
    settings = Settings(_env_file=None, database_path=tmp_path / "db.sqlite3", accounting_provider="sampleledger")
    response = TestClient(create_app(settings=settings)).get("/ready")
    return response.json().get("detail", response.json())


def test_ready_reports_a_plugin_connectors_writeback_from_the_connector(tmp_path, plugins):
    body = _ready(tmp_path, plugins, "sample_connector:create")
    assert body["accounting_connector_configured"] is True
    assert body["live_erp_writeback_enabled"] is True


def test_ready_reports_an_unconfigured_or_blocked_plugin_connector(tmp_path, plugins):
    body = _ready(tmp_path, plugins, "sample_connector:create_unconfigured")
    assert body["accounting_connector_configured"] is False
    assert body["live_erp_writeback_enabled"] is False
    assert body["status"] == "not_ready"


def test_an_entry_point_naming_a_dotted_attribute_loads(tmp_path, plugins):
    plugins(sampleledger="sample_connector:SampleFactory.create")

    workflow = build_workflow(
        Settings(_env_file=None, database_path=tmp_path / "db.sqlite3", accounting_provider="sampleledger")
    )

    assert workflow.accounting.name == "sampleledger"


def test_a_connector_name_is_matched_without_regard_to_case(tmp_path, monkeypatch, plugins):
    plugins(Xero="sample_connector:create")

    settings = Settings(_env_file=None, database_path=tmp_path / "db.sqlite3", accounting_provider="Xero")
    assert build_workflow(settings).accounting.name == "sampleledger"
    assert _start_with_dotenv(tmp_path, monkeypatch, "XERO_CLIENT_ID=abc").accounting_provider == "mock"


def _mainnet_settings(tmp_path, connector):
    from mainnet_settings import MAINNET

    return Settings(
        _env_file=None,
        database_path=tmp_path / "db.sqlite3",
        payment_provider="local",
        **{**MAINNET, "accounting_provider": connector},
    )


def test_mainnet_refuses_a_connector_that_does_not_declare_it(tmp_path, plugins):
    from arc_payables.connectors import ConnectorNotMainnetReady

    plugins(sampleledger="sample_connector:create")
    with pytest.raises(ConnectorNotMainnetReady, match="supports_mainnet"):
        build_workflow(_mainnet_settings(tmp_path, "sampleledger"))


def test_mainnet_refuses_a_declared_connector_that_cannot_prove_it_reaches_a_ledger(tmp_path, plugins):
    from arc_payables.connectors import ConnectorNotMainnetReady

    plugins(sampleledger="sample_connector:create_declared")
    with pytest.raises(ConnectorNotMainnetReady, match="probe"):
        build_workflow(_mainnet_settings(tmp_path, "sampleledger"))


def test_mainnet_starts_with_a_connector_that_declares_and_probes(tmp_path, plugins):
    plugins(sampleledger="sample_connector:create_mainnet")
    assert build_workflow(_mainnet_settings(tmp_path, "sampleledger")).accounting.supports_mainnet is True


def test_erpnext_declares_mainnet_support(tmp_path):
    workflow = build_workflow(_mainnet_settings(tmp_path, "frappe"))
    assert isinstance(workflow.accounting, FrappeAccountingConnector)
