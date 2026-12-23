"""What the sign-in refuses to believe from an identity provider, and the exact limits it applies."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from test_oidc_auth import browser, desk, sign_in  # noqa: F401

from arc_payables import auth


def _paths(provider) -> list[str]:
    return [request.url.path for request in provider.requests]


def _refused(answer) -> tuple[int, str]:
    _client, response = answer
    return response.status_code, response.json()["detail"]["code"]


@pytest.fixture
def sign_in_with(desk, monkeypatch):  # noqa: F811
    """Sign in with claims given in seconds from now, so one can sit exactly on a limit.

    The second is read when the test starts: the JWT library compares with the real clock, 15 seconds either way.
    """
    now = int(time.time())
    monkeypatch.setattr(auth, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))

    def attempt(**seconds):
        claims = {"iat": 0, "auth_time": 0, "exp": 900, **seconds}
        desk[2].claim_overrides = {name: now + offset for name, offset in claims.items()}
        return sign_in(desk, "reader")

    return attempt


def test_discovery_for_another_issuer_is_refused(desk):  # noqa: F811
    desk[2].metadata_overrides = {"issuer": "https://other.example"}
    assert browser(desk).get("/auth/login", follow_redirects=False).status_code == 503


@pytest.mark.parametrize("keys", [None, "key", [], [{}] * 51])
def test_a_key_list_that_is_missing_empty_or_too_long_is_refused(desk, monkeypatch, keys):  # noqa: F811
    monkeypatch.setattr(desk[2], "jwks", lambda: {"keys": keys})
    assert browser(desk).get("/auth/login", follow_redirects=False).status_code == 503


def test_the_code_is_not_sent_to_a_provider_that_wants_another_client_authentication(desk):  # noqa: F811
    desk[2].metadata_overrides = {"token_endpoint_auth_methods_supported": ["private_key_jwt"]}
    assert _refused(sign_in(desk, "reader")) == (503, "oidc_unavailable")
    assert "/token" not in _paths(desk[2])


def test_two_keys_with_one_id_are_ambiguous(desk, monkeypatch):  # noqa: F811
    (key,) = desk[2].jwks()["keys"]
    monkeypatch.setattr(desk[2], "jwks", lambda: {"keys": [key, key]})
    assert _refused(sign_in(desk, "reader")) == (401, "oidc_invalid")


@pytest.mark.parametrize("purpose", [{"use": "enc"}, {"alg": "RS512"}])
def test_a_key_published_for_something_else_does_not_sign_anyone_in(desk, monkeypatch, purpose):  # noqa: F811
    (key,) = desk[2].jwks()["keys"]
    monkeypatch.setattr(desk[2], "jwks", lambda: {"keys": [{**key, **purpose}]})
    assert _refused(sign_in(desk, "reader")) == (401, "oidc_invalid")


def test_a_signing_key_shorter_than_2048_bits_is_refused(desk):  # noqa: F811
    desk[2].key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    assert _refused(sign_in(desk, "reader")) == (401, "oidc_invalid")


@pytest.mark.parametrize(
    "token,answer",
    [
        ("x" * 32768, (401, "oidc_invalid")),
        ("x" * 32769, (503, "oidc_unavailable")),
        (["x"], (503, "oidc_unavailable")),
    ],
    ids=["at-the-limit", "too-long", "not-text"],
)
def test_only_a_text_of_at_most_32768_characters_is_read_as_a_token(desk, monkeypatch, token, answer):  # noqa: F811
    monkeypatch.setattr(desk[2], "exchange", lambda _data: (200, {"id_token": token}))
    assert _refused(sign_in(desk, "reader")) == answer


@pytest.mark.parametrize(
    "seconds",
    [
        {"iat": -10, "exp": 0},
        {"iat": 5, "exp": 5},
        {"auth_time": 16},
        {"auth_time": -900},
    ],
)
def test_a_token_that_just_ended_or_a_sign_in_that_is_too_old_is_refused(sign_in_with, seconds):
    assert _refused(sign_in_with(**seconds)) == (401, "oidc_invalid")


@pytest.mark.parametrize("seconds", [{"exp": 1}, {"auth_time": 15}, {"auth_time": -899}])
def test_a_token_just_inside_its_limits_signs_in(sign_in_with, seconds):
    assert sign_in_with(**seconds)[1].status_code == 303


def test_an_audience_list_with_only_this_client_needs_no_authorized_party(desk):  # noqa: F811
    desk[2].claim_overrides = {"aud": [desk[2].client_id]}
    assert sign_in(desk, "reader")[1].status_code == 303


@pytest.mark.parametrize("refresh,seconds", [(False, 300), (True, 15)])
def test_provider_keys_are_fetched_again_once_their_time_is_up(desk, monkeypatch, refresh, seconds):  # noqa: F811
    identity, clock = desk[0].state.identity_auth, SimpleNamespace(monotonic=lambda: 1000)
    monkeypatch.setattr(auth, "time", clock)
    identity.configuration()
    fetched = len(desk[2].requests)

    clock.monotonic = lambda: 1000 + seconds - 1
    identity.configuration(refresh=refresh)
    assert len(desk[2].requests) == fetched

    clock.monotonic = lambda: 1000 + seconds
    identity.configuration(refresh=refresh)
    assert len(desk[2].requests) == 2 * fetched


@pytest.mark.parametrize(
    "method,path,status",
    [
        ("GET", "/auth/login", 503),
        ("GET", "/auth/callback", 503),
        ("GET", "/auth/session", 401),
        ("POST", "/auth/logout", 401),
        ("POST", "/auth/revoke", 401),
    ],
)
def test_without_an_identity_provider_the_sign_in_routes_say_so(runtime, method, path, status):
    client = TestClient(runtime["client"].app, raise_server_exceptions=False)
    response = client.request(method, path, json={"subject": "reader"} if path == "/auth/revoke" else None)
    assert (response.status_code, response.json()["detail"]["code"]) == (status, "identity_required")
