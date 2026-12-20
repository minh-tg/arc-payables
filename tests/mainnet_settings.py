"""Settings that a mainnet deployment must carry, for tests that build one.

Mainnet needs the unaudited-guard acknowledgement, individual identity (AUTH_MODE=oidc) and a real
accounting provider. The values here are syntactically valid and never contacted.
"""

MAINNET = {
    "arc_network": "mainnet",
    "arc_mainnet_acknowledge_unaudited_guard": True,
    # Mainnet refuses simulated accounting. Tests that need the mock connector inject it directly.
    "accounting_provider": "frappe",
    "auth_mode": "oidc",
    "oidc_issuer": "https://identity.example",
    "oidc_client_id": "arc-payables-test",
    "oidc_redirect_uri": "https://payables.example/auth/callback",
    "oidc_subject_roles": {"payer-subject": ("payer",), "approver-subject": ("approver",)},
}
