"""The README says to copy .env.example. The service has to start with that copy, unchanged."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from arc_payables.api import create_app
from arc_payables.settings import Settings

EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


def _lines() -> list[tuple[str, str]]:
    lines = [line for line in EXAMPLE.read_text().splitlines() if line and not line.startswith("#")]
    return [tuple(line.split("=", 1)) for line in lines]


@pytest.mark.parametrize("passed_as", ["file", "environment"])
def test_the_service_starts_with_a_copy_of_the_example(tmp_path, monkeypatch, passed_as):
    monkeypatch.chdir(tmp_path)
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    if passed_as == "file":
        (tmp_path / ".env").write_text(EXAMPLE.read_text())
    else:
        # What Compose does with env_file.
        for name, value in _lines():
            monkeypatch.setenv(name, value)
    settings = Settings(database_path=tmp_path / "copy.sqlite3")
    assert (settings.payment_provider, settings.accounting_provider) == ("mock", "mock")
    with TestClient(create_app(settings=settings)) as client:
        assert client.get("/ready").status_code == 200


def test_the_example_names_no_setting_twice():
    names = [name for name, _ in _lines()]
    assert sorted(set(names)) == sorted(names)
