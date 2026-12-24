from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from arc_payables.api import create_app
from arc_payables.request_limit import MAX_BODY_BYTES
from arc_payables.settings import Settings


@pytest.fixture
def client(tmp_path):
    settings = Settings(
        _env_file=None,
        database_path=tmp_path / "limit.sqlite3",
        environment="test",
        auth_mode="testnet_tokens",
        api_key="the-key",
        approval_token="the-token",
    )
    return TestClient(create_app(settings=settings))


JSON = {"Content-Type": "application/json"}


@pytest.mark.parametrize("path", ["/invoices", "/invoices/csv", "/invoices/upload", "/auth/revoke"])
def test_a_body_above_the_limit_is_refused_without_a_key(client, path):
    response = client.post(path, content=b"a" * (MAX_BODY_BYTES + 1), headers=JSON)
    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "body_too_large"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_a_body_without_a_stated_length_is_cut_off_at_the_limit(client):
    sent = 0

    def endless():
        nonlocal sent
        while sent < 50 * MAX_BODY_BYTES:
            sent += 65_536
            yield b"a" * 65_536

    response = client.post("/invoices", content=endless(), headers=JSON)
    assert "content-length" not in response.request.headers
    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "body_too_large"


def test_a_body_at_the_limit_still_reaches_the_sign_in_check(client):
    padding = MAX_BODY_BYTES - len(json.dumps({"content": ""}))
    body = json.dumps({"content": "a" * padding}).encode()
    assert len(body) == MAX_BODY_BYTES
    assert client.post("/invoices/csv", content=body, headers=JSON).status_code == 401


@pytest.mark.parametrize("character", ["a", "\u0001", "\N{GRINNING FACE}"])
def test_the_largest_text_fits_however_it_is_written(client, character):
    body = json.dumps({"content": character * 200_000}).encode()
    assert client.post("/invoices/csv", content=body, headers=JSON).status_code == 401
