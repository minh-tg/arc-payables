"""Settings that a mainnet deployment must carry, for tests that build one.

Mainnet needs the unaudited-guard acknowledgement and individual identity (AUTH_MODE=oidc). The
identity values here are syntactically valid and never contacted.
"""

MAINNET = {
    "arc_network": "mainnet",
    "arc_mainnet_acknowledge_unaudited_guard": True,
    "auth_mode": "oidc",
    "oidc_issuer": "https://identity.example",
    "oidc_client_id": "arc-payables-test",
    "oidc_redirect_uri": "https://payables.example/auth/callback",
    "oidc_subject_roles": {"payer-subject": ("payer",), "approver-subject": ("approver",)},
}
