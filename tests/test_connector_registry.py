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

    workflow = build_workflow(Settings(_env_file=None, database_path=tmp_path / "db.sqlite3", accounting_provider="frappe"))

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

    assert _accounting_check(workflow, settings) == {"name": "accounting", "ok": True, "detail": "the sample ledger answered"}
