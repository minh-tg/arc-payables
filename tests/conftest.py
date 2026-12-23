from __future__ import annotations

import ipaddress
import socket
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from arc_payables.api import create_app
from arc_payables.mock_adapters import MockAccountingConnector, MockPaymentProvider
from arc_payables.seed import seed_demo
from arc_payables.settings import Settings
from arc_payables.store import SQLiteEvidenceStore

pytest_plugins = ["pytester"]

_real_connect = socket.socket.connect
# Code under test often catches the refusal and reports the endpoint as unreachable, so each blocked
# address is also recorded and the test fails at teardown.
_blocked: list[object] = []


def _loopback_only_connect(self, address):
    """The suite is hermetic: a test that reaches past this machine fails instead of passing on a live answer."""
    if isinstance(address, tuple):
        host = address[0]
        try:
            allowed = ipaddress.ip_address(host).is_loopback
        except ValueError:
            allowed = host == "localhost"
        if not allowed:
            _blocked.append(address)
            raise OSError(f"tests may not connect to {address}; inject a fake client instead")
    return _real_connect(self, address)


@pytest.fixture(autouse=True)
def _no_network(request):
    _blocked.clear()
    yield
    if _blocked and "allow_blocked_connect" not in request.keywords:
        attempts = ", ".join(str(address) for address in _blocked)
        pytest.fail(f"tried to connect past this machine: {attempts}; inject a fake client instead")


def pytest_configure(config):
    socket.socket.connect = _loopback_only_connect


def pytest_unconfigure(config):
    socket.socket.connect = _real_connect


@pytest.fixture
def runtime(tmp_path: Path):
    settings = Settings(_env_file=None, database_path=tmp_path / "arc_payables.sqlite3")
    store = SQLiteEvidenceStore(settings.database_path)
    store.initialize()
    payment = MockPaymentProvider(store)
    store.set_audit_signer(payment.signer)
    legitimate_id, suspicious_id = seed_demo(store)
    accounting = MockAccountingConnector(
        store,
        invoice_currency=settings.frappe_invoice_currency or "USD",
        settlement_to_invoice_rate=settings.settlement_to_invoice_rate,
    )
    app = create_app(settings=settings, store=store, accounting=accounting, payment_provider=payment)
    client = TestClient(app)
    return {
        "settings": settings,
        "store": store,
        "accounting": accounting,
        "payment": payment,
        "workflow": app.state.workflow,
        "client": client,
        "legitimate_id": legitimate_id,
        "suspicious_id": suspicious_id,
    }
