"""Settings that a mainnet deployment must carry, for tests that build one.

Mainnet needs the unaudited-guard acknowledgement, individual identity (AUTH_MODE=oidc) and a real
accounting provider. The values here are syntactically valid and never contacted.
"""

MAINNET = {
    "arc_network": "mainnet",
    "arc_mainnet_acknowledge_unaudited_guard": True,
    # Mainnet refuses simulated accounting. Tests that need the mock connector inject it directly.
    "accounting_provider": "frappe",
    # It refuses the simulated sanctions check too. Tests that need a clear answer inject one.
    "screening_provider": "opensanctions",
    "auth_mode": "oidc",
    "oidc_issuer": "https://identity.example",
    "oidc_client_id": "arc-payables-test",
    "oidc_redirect_uri": "https://payables.example/auth/callback",
    "oidc_subject_roles": {"payer-subject": ("payer",), "approver-subject": ("approver",)},
}


def simulate_clear_screening(monkeypatch):
    """Answer the sanctions check from the demo data, which no mainnet setting allows any more."""
    from arc_payables import runtime
    from arc_payables.screening import FixtureScreeningProvider

    monkeypatch.setattr(runtime, "build_screening_provider", lambda _settings, store: FixtureScreeningProvider(store))
