from __future__ import annotations

import os
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

# Live endpoints and credentials the hosted demo profile refuses. The failure names the variable
# and never reads its value into the message, because a startup log must not carry a secret.
HOSTED_FORBIDDEN_FIELDS = (
    "circle_api_key",
    "circle_entity_secret",
    "circle_wallet_id",
    "circle_wallet_address",
    "circle_guard_address",
    "frappe_url",
    "frappe_api_key",
    "frappe_api_secret",
    "planner_base_url",
    "planner_model",
    "planner_api_key",
    "opensanctions_api_key",
    "alert_webhook_url",
    "permit_signing_private_key",
    "local_payment_private_key",
    "pkcs11_user_pin",
)

# A field is a credential when Pydantic is told not to repr it, or when its name carries one of
# these pieces. The check runs against the Settings model, so a new secret field is refused without
# anyone editing a list; HOSTED_ALLOWED_SECRETS is the only place a credential can be admitted.
_SECRET_NAME_PARTS = frozenset({"token", "secret", "password", "credential", "pin"})
_SECRET_NAME_SUFFIXES = ("api_key", "private_key")

# Credential-shaped fields the hosted profile still accepts, each with the reason. Empty by design:
# the mock console runs as the demo identity, so it holds no application or provider secret.
HOSTED_ALLOWED_SECRETS: dict[str, str] = {}


def looks_like_a_secret_field(name: str, field) -> bool:
    """True when a settings field holds a credential, judged from the model, not a hand list."""
    return not field.repr or name.endswith(_SECRET_NAME_SUFFIXES) or bool(_SECRET_NAME_PARTS & set(name.split("_")))


def hosted_forbidden_fields() -> tuple[str, ...]:
    """Every variable the hosted profile refuses: live endpoints plus every credential field.

    Derived from the model so a future secret field is refused on the same day it is added.
    """
    credentials = {name for name, field in Settings.model_fields.items() if looks_like_a_secret_field(name, field)}
    return tuple(sorted((set(HOSTED_FORBIDDEN_FIELDS) | credentials) - set(HOSTED_ALLOWED_SECRETS)))


def _env_flag(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


#: Said after "Production" and "ARC_NETWORK=mainnet". The fixture answers from a list in the demo data.
_SCREENING_REQUIRED = (
    "needs a real sanctions check. Set SCREENING_PROVIDER=opensanctions, or SCREENING_PROVIDER=unavailable to have a "
    "person review every invoice; fixture only simulates the check."
)


def _hosted_violation(values: dict[str, object]) -> str | None:
    """The first reason the hosted profile cannot start, or None. Never names a value."""
    if not values.get("hosted_demo"):
        return None
    if values.get("payment_provider") != "mock":
        return "Hosted demo requires PAYMENT_PROVIDER=mock."
    if values.get("accounting_provider") != "mock":
        return "Hosted demo requires ACCOUNTING_PROVIDER=mock."
    if values.get("screening_provider") != "fixture":
        return "Hosted demo requires SCREENING_PROVIDER=fixture."
    if (values.get("arc_network") or "testnet") != "testnet":
        return "Hosted demo requires ARC_NETWORK=testnet."
    for name in hosted_forbidden_fields():
        if values.get(name):
            return f"Hosted demo must not set {name.upper()}."
    return None


class _WithoutConnectorSettings(PydanticBaseSettingsSource):
    """The .env source minus settings that belong to an installed plug-in connector.

    A connector reads its own settings, named with its entry-point name as prefix (XERO_* for a
    connector named xero). Without this, putting them in .env would stop the service starting,
    because unknown names are refused to catch typos; that refusal still applies to everything else.
    """

    def __init__(self, settings_cls, inner: PydanticBaseSettingsSource):
        super().__init__(settings_cls)
        self.inner = inner

    def get_field_value(self, field, field_name):  # pragma: no cover - __call__ is used instead
        return None, field_name, False

    def __call__(self) -> dict[str, object]:
        from .connectors import BUILT_IN, available

        prefixes = tuple(f"{name}_" for name in available() if name not in BUILT_IN)
        return {
            key: value
            for key, value in self.inner().items()
            if not (prefixes and key.lower().startswith(prefixes) and key.lower() not in Settings.model_fields)
        }


class Settings(BaseSettings):
    # `extra="forbid"`: a settings name that does not exist must fail, not be dropped. The unit
    # values (`max_invoice_units`, `min_reserve_units`) are derived properties, so passing them as
    # fields looks plausible and would otherwise leave the real limit untouched while reporting the
    # intended one. A live run discovered this while believing its reserve was 1 USDC.
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", case_sensitive=False, extra="forbid")

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        return (
            init_settings,
            env_settings,
            _WithoutConnectorSettings(settings_cls, dotenv_settings),
            file_secret_settings,
        )

    app_name: str = "Arc Payables AP Agent"
    environment: str = "local"
    # Hosted demo profile. HOSTED_DEMO=1 must refuse to start with a live provider or a live
    # credential; see validate_hosted_profile. The flag only labels the console, never enables a
    # live path.
    hosted_demo: bool = False
    database_path: Path = Path("data/arc_payables.sqlite3")
    payment_provider: Literal["mock", "circle", "local"] = "mock"
    # Any installed accounting connector by name; "mock" and "frappe" are built in. See
    # arc_payables.connectors for how a package registers one.
    accounting_provider: str = "mock"
    # Which Arc network payments are signed for and sent on. Mainnet moves real USDC through a
    # guard contract that has not had an external audit, so it also needs the acknowledgement below.
    arc_network: Literal["testnet", "mainnet"] = "testnet"
    arc_mainnet_acknowledge_unaudited_guard: bool = False
    policy_version: str = "arc-payables-ap-v1"
    # Background worker. The loop reconciles, retries and re-screens on its own; paying on its own
    # is opt-in, because deciding when to spend unattended is a policy choice and not a default.
    worker_interval_seconds: int = 60
    worker_autopay: bool = False
    # On Arc mainnet, unattended payment moves real USDC with no person on record, so it needs this
    # second, explicit opt-in on top of WORKER_AUTOPAY.
    worker_mainnet_autopay: bool = False
    # Discovery is a separate switch from payment. It imports and evaluates what the ledger still
    # owes, so the queue stays current without a person, but it never approves anything: an invoice
    # that fails a policy check escalates exactly as a hand-imported one would. Off in `run_pass`
    # so a direct caller states what it wants; on here so the deployed loop keeps its own queue up
    # to date. Payment stays governed by `worker_autopay`.
    worker_intake: bool = True
    worker_max_actions_per_pass: int = 25
    # A payment authorized but never confirmed as handed over (a crash between the two) is resumed
    # only once its record has not moved for this long. It must exceed the longest provider wait,
    # or a pass would race a submission another process is still waiting on.
    payment_resume_after_seconds: int = Field(default=300, ge=60)

    # Retrying a broken ledger write forever is noise; not retrying it is a silent leak. Back off
    # instead, per payment, and keep the reason on the record.
    writeback_backoff_seconds: int = 60
    writeback_backoff_max_seconds: int = 3600
    # How long one writeback holds its claim. An uncertain write keeps the claim, and waits it out
    # rather than racing the remote call it does not know the outcome of.
    writeback_lease_seconds: int = 120

    # Alerting is off until a destination is configured. Nothing here invents a channel.
    alert_webhook_url: str | None = None
    alert_min_interval_seconds: int = 3600
    alert_after_consecutive_failures: int = 3

    # Local backups written from the console or the CLI. An off-host copy is the CLI's `--hook`, so
    # the console never ships data anywhere on its own.
    backup_directory: Path = Path("data/backups")
    backup_keep: int = 48
    # On top of the newest ones, one backup per day stays for this many days. A mistake is often noticed late.
    backup_keep_days: int = Field(default=14, ge=0)
    # With real payments, someone is told when the newest good backup is older than this. 0 turns it off.
    backup_alert_after_minutes: int = Field(default=60, ge=0)

    max_invoice_usdc: Decimal = Decimal("1000")
    # The limit above is per invoice. These two stop many small ones from adding up without a reviewer. Empty
    # means the limit per invoice for a supplier in 7 days, and five times that for everyone in 24 hours.
    max_supplier_week_usdc: Decimal | None = Field(default=None, ge=0)
    max_day_usdc: Decimal | None = Field(default=None, ge=0)
    min_reserve_usdc: Decimal = Decimal("2000")
    # From this amount on, an invoice that needs a reviewer needs two different ones. Empty turns the rule off,
    # and 0 applies it to every invoice that needs a reviewer.
    second_approver_from_usdc: Decimal | None = Field(default=None, ge=0)
    max_treasury_snapshot_age_seconds: int = 90
    permit_lifetime_seconds: int = 300
    # How long past its expiry a permit is treated as possibly still settling. The guard rejects a
    # permit once block time reaches the expiry; the margin covers local and chain clock drift.
    permit_expiry_margin_seconds: int = Field(default=120, ge=30)
    payment_due_window_days: int = 3
    discount_min_percent: Decimal = Decimal("0")
    # Operator-declared business priorities, never inferred from invoice prose. Advisory only.
    critical_supplier_ids: tuple[str, ...] = ()
    approval_token: str | None = None
    api_key: str | None = None

    # Individual identities for one business per deployment. Demo credentials cannot
    # be used with external providers; shared testnet tokens require explicit opt-in.
    auth_mode: Literal["demo", "oidc", "testnet_tokens"] = "demo"
    metrics_api_key: str | None = Field(default=None, repr=False)
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = Field(default=None, repr=False)
    oidc_redirect_uri: str | None = None
    oidc_subject_roles: dict[str, tuple[Literal["reader", "operator", "approver", "payer", "admin"], ...]] = Field(
        default_factory=dict
    )
    oidc_mfa_claim: Literal["amr", "acr"] = "amr"
    oidc_mfa_values: tuple[str, ...] = ("mfa",)
    oidc_session_seconds: int = Field(default=900, ge=60, le=3600)
    oidc_max_auth_age_seconds: int = Field(default=900, ge=60, le=3600)
    oidc_clock_skew_seconds: int = Field(default=15, ge=0, le=60)
    oidc_timeout_seconds: float = Field(default=5, gt=0, le=30)
    oidc_allow_insecure_localhost: bool = False

    @model_validator(mode="after")
    def validate_identity_configuration(self):
        from ipaddress import ip_address
        from urllib.parse import urlsplit

        if self.environment.strip().lower() == "production" and self.auth_mode != "oidc":
            raise ValueError("Production requires AUTH_MODE=oidc.")
        if self.environment.strip().lower() == "production":
            # A production deployment must not keep the policy key in the process environment
            # alongside the application, and must pin the address the guard expects. The
            # environment backend stays available for testnet and local development.
            if (self.signer_backend or "env").lower() == "env":
                raise ValueError(
                    "Production requires SIGNER_BACKEND=pkcs11; an environment-held policy key is not accepted."
                )
            if not (self.permit_signing_address or "").strip():
                raise ValueError(
                    "Production requires PERMIT_SIGNING_ADDRESS so a wrong policy key is refused at start-up."
                )
            if self.payment_provider == "mock":
                raise ValueError("Production requires PAYMENT_PROVIDER=circle or local; mock only simulates payments.")
            if self.accounting_provider == "mock":
                raise ValueError("Production requires a real ACCOUNTING_PROVIDER; mock only simulates the books.")
            if self.screening_provider == "fixture":
                raise ValueError(f"Production {_SCREENING_REQUIRED}")
        if self.auth_mode == "testnet_tokens" and self.environment.strip().lower() not in {
            "local",
            "test",
            "testnet",
            "development",
        }:
            raise ValueError("Shared tokens are restricted to explicit local/testnet development.")
        if self.auth_mode != "oidc":
            return self
        if not all(
            (
                self.oidc_issuer,
                self.oidc_client_id,
                self.oidc_redirect_uri,
                self.oidc_subject_roles,
                self.oidc_mfa_values,
            )
        ):
            raise ValueError("OIDC requires issuer, client ID, redirect URI, subject roles and MFA values.")
        if self.environment.strip().lower() == "production" and self.oidc_allow_insecure_localhost:
            raise ValueError("Production OIDC cannot permit insecure localhost.")
        for value in (self.oidc_issuer, self.oidc_redirect_uri):
            url = urlsplit(value)
            try:
                loopback = url.hostname == "localhost" or ip_address(url.hostname).is_loopback
            except ValueError:
                loopback = False
            if (
                not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
                or (
                    url.scheme != "https"
                    and not (self.oidc_allow_insecure_localhost and loopback and url.scheme == "http")
                )
            ):
                raise ValueError("OIDC URLs require HTTPS; explicit loopback HTTP is for development only.")
        if urlsplit(self.oidc_redirect_uri).path != "/auth/callback":
            raise ValueError("OIDC redirect URI must use /auth/callback.")
        for subject, roles in self.oidc_subject_roles.items():
            if not subject.strip() or not roles:
                raise ValueError("Each OIDC subject needs at least one role.")
            if "approver" in roles and ({"operator", "payer", "admin"} & set(roles)):
                raise ValueError("Approver credentials must be separate from operator, payer and admin credentials.")
        approvers = sum("approver" in roles for roles in self.oidc_subject_roles.values())
        if self.second_approver_from_usdc is not None and approvers < 2:
            raise ValueError("SECOND_APPROVER_FROM_USDC needs at least two people with the approver role.")
        return self

    @field_validator("second_approver_from_usdc", "max_supplier_week_usdc", "max_day_usdc", mode="before")
    @classmethod
    def empty_means_not_set(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("frappe_time_zone")
    @classmethod
    def known_time_zone(cls, value: str | None) -> str | None:
        name = (value or "").strip()
        if not name:
            return None
        try:
            ZoneInfo(name)
        except (ValueError, OSError, LookupError):
            raise ValueError(f"FRAPPE_TIME_ZONE={name!r} is not a time zone, such as Europe/Berlin.") from None
        return name

    @field_validator("accounting_provider")
    @classmethod
    def known_accounting_connector(cls, value: str) -> str:
        from .connectors import available

        name = value.strip().lower()
        if name not in available():
            raise ValueError(
                f"ACCOUNTING_PROVIDER={name!r} names no installed connector; installed: {', '.join(sorted(available()))}."
            )
        return name

    @model_validator(mode="after")
    def validate_network(self):
        """Fill network defaults, and refuse mainnet unless it was asked for in full."""
        network = self.network
        if not self.circle_rpc_url:
            self.circle_rpc_url = network.rpc_url
        if not self.local_payment_rpc_url:
            self.local_payment_rpc_url = network.rpc_url
        if self.arc_network == "mainnet":
            if not self.arc_mainnet_acknowledge_unaudited_guard:
                raise ValueError(
                    "ARC_NETWORK=mainnet moves real USDC through a PaymentVault contract that has not been "
                    "audited. Set ARC_MAINNET_ACKNOWLEDGE_UNAUDITED_GUARD=true to accept that."
                )
            if self.payment_provider == "mock":
                raise ValueError(
                    "ARC_NETWORK=mainnet needs PAYMENT_PROVIDER=circle or local; mock payments are testnet only."
                )
            if self.accounting_provider == "mock":
                # Real USDC must not be paid against supplier records and wallets that live only in
                # this database's fixtures, with no accounting system behind them.
                raise ValueError(
                    "ARC_NETWORK=mainnet needs a real ACCOUNTING_PROVIDER; mock accounting is testnet only."
                )
            if self.screening_provider == "fixture":
                raise ValueError(f"ARC_NETWORK=mainnet {_SCREENING_REQUIRED}")
            if self.auth_mode != "oidc":
                # Shared tokens let anyone holding them pay real USDC, and no approval would name a
                # person. Individual sign-in with MFA is required; a hardware signing key is not.
                raise ValueError(
                    "ARC_NETWORK=mainnet requires AUTH_MODE=oidc, so approvals and payments made through the API name a person."
                )
        return self

    @property
    def network(self):
        from .domain import arc_network

        return arc_network(self.arc_network)

    @model_validator(mode="after")
    def validate_hosted_profile(self):
        """HOSTED_DEMO=1 is mock-only: it refuses every live provider and credential.

        A public host can inherit environment variables it did not set, so the profile fails at
        import time instead of serving a console that could reach a live provider. The error names
        the variable and never its value.
        """
        violation = _hosted_violation(
            {
                "hosted_demo": self.hosted_demo,
                "payment_provider": self.payment_provider,
                "accounting_provider": self.accounting_provider,
                "screening_provider": self.screening_provider,
                "arc_network": self.arc_network,
                **{name: getattr(self, name) for name in hosted_forbidden_fields()},
            }
        )
        if violation:
            raise ValueError(violation)
        return self

    # Policy signer. `env` holds the key in the environment (testnet/MVP); `pkcs11`
    # keeps it on a PKCS#11 token (HSM, or a SoftHSM2 double in tests only).
    # `kms` remains an unimplemented fail-closed placeholder. The key or token is
    # read only by the payment service.
    signer_backend: Literal["env", "pkcs11", "kms"] = "env"
    pkcs11_lib_path: str | None = None
    pkcs11_slot: int | None = None
    pkcs11_key_label: str | None = None
    pkcs11_key_id_hex: str = "01"
    pkcs11_user_pin: str | None = Field(default=None, repr=False)
    pkcs11_test_backend: bool = False
    permit_signing_address: str | None = None
    # Policy signing addresses no longer in use whose historical audit signatures must
    # still verify after a rotation or compromise. Listed explicitly, so nothing is
    # accepted implicitly.
    permit_signing_retired_addresses: tuple[str, ...] = ()

    @property
    def policy_signing_configured(self) -> bool:
        """True when the configured backend can produce a policy signature."""
        backend = (self.signer_backend or "env").lower()
        if backend == "env":
            return bool(self.permit_signing_private_key and self.permit_signing_private_key.strip())
        if backend == "pkcs11":
            from .pkcs11_signer import pkcs11_settings_present

            return pkcs11_settings_present(self)
        return False

    # Advisory decision layer. Optional by design: everything works with the deterministic
    # policy alone. `policy` uses no advisory layer at all, `heuristics` is the fast
    # explainable layer, and `dual_process` adds a bounded planner for judgement calls.
    # A deliberating planner can never authorize anything; the policy and the guard decide.
    decision_layer: Literal["policy", "heuristics", "dual_process"] = "heuristics"
    planner_base_url: str | None = None
    planner_api_key: str | None = Field(default=None, repr=False)
    planner_model: str | None = None
    planner_timeout_seconds: float = 20.0
    planner_max_tokens: int = 700

    # Screening. `fixture` keeps the local demo deterministic; `opensanctions` is the first
    # real provider; `unavailable` is the fail-closed failure-injection implementation.
    screening_provider: Literal["fixture", "opensanctions", "unavailable"] = "fixture"
    screening_timeout_seconds: float = 15.0
    screening_positive_match_policy: Literal["block", "review"] = "block"
    # How to treat a counterparty whose screening is unclear (inconclusive or unavailable).
    # `review` (default) requires a human, which is the fail-closed posture. `limit` instead
    # allows an unattended payment up to a reduced share of the automatic limit, which is the
    # risk-tiered behaviour a mature desk would use. A flagged counterparty always requires a
    # human either way.
    screening_medium_tier_handling: Literal["review", "limit"] = "review"
    # How often an existing counterparty is re-screened by the monitoring pass.
    rescreen_interval_hours: int = 24
    opensanctions_api_key: str | None = Field(default=None, repr=False)
    opensanctions_base_url: str = "https://api.opensanctions.org"
    opensanctions_dataset: str = "default"
    opensanctions_review_threshold: float = 0.5
    opensanctions_limit: int = 5

    # Deterministic supplier and invoice signals. No model call: each check compares the
    # invoice with records the store already holds, and the two review checks can be cleared
    # by a human acknowledgement while the duplicate is a hard hold that no acknowledgement clears.
    # Duplicate numbers are compared after NFKC, casefold, punctuation removal and leading-zero
    # stripping, over this window, in settlement USDC.
    risk_duplicate_window_days: int = 365
    risk_near_amount_window_days: int = 30
    risk_near_amount_tolerance_percent: Decimal = Decimal("2")
    # 0 disables the supplier-record-changed review. The accounting system's `modified` time
    # moves on any Supplier edit, including the human `wallet verified` tick this product
    # requires before the first payment, so a non-zero window would hold the normal flow right
    # after a person verified the wallet. Operators who accept that trade-off may enable it.
    risk_supplier_record_review_days: int = 0
    risk_history_window_days: int = 180
    risk_history_min_paid_count: int = 5
    risk_amount_outlier_multiple: Decimal = Decimal("3")

    # Circle Developer-Controlled Wallets, on the configured Arc network.
    circle_api_key: str | None = None
    circle_entity_secret: str | None = None
    circle_wallet_id: str | None = None
    circle_wallet_address: str | None = None
    circle_guard_address: str | None = None
    # Empty means the configured network's public endpoint.
    circle_rpc_url: str | None = None
    # Circle's real API base by default; overridable so the documented integration can be
    # exercised against the local credential-free test executor.
    circle_api_base_url: str = "https://api.circle.com/v1/w3s"
    permit_signing_private_key: str | None = Field(default=None, repr=False)
    circle_poll_interval_seconds: float = 2.0
    circle_confirmation_timeout_seconds: int = 90

    # Circle webhook receiver. The route is refused unless the Circle provider is configured, and
    # the signature is the only credential it accepts, so the only knobs are the request bound and
    # how long a fetched signing key is cached.
    circle_webhook_max_body_bytes: int = 65536
    circle_webhook_key_cache_seconds: int = 3600

    # Exception-case draft note. The planner writes at most this many characters, and the
    # deterministic fallback template carries the same cap so the two cannot diverge.
    case_draft_max_chars: int = 240

    # Local-key (EOA) executor: an alternative to Circle's Developer-Controlled Wallets. The payer
    # key is held locally, on the configured Arc network, and the guard's on-chain budget limits
    # apply exactly as they do for Circle. On mainnet that key controls real USDC.
    local_payment_private_key: str | None = Field(default=None, repr=False)
    local_payment_address: str | None = None
    local_payment_rpc_url: str | None = None
    local_payment_guard_address: str | None = None
    local_payment_timeout_seconds: float = 20.0
    local_payment_receipt_timeout_seconds: float = 90.0
    local_payment_log_lookback_blocks: int = 20_000

    # Frappe API v1. Live writeback is disabled unless every accounting mapping value below
    # is explicitly configured and verified against the sandbox chart of accounts.
    frappe_url: str | None = None
    frappe_api_key: str | None = Field(default=None, repr=False)
    frappe_api_secret: str | None = Field(default=None, repr=False)
    frappe_timeout_seconds: float = 12.0
    frappe_supplier_wallet_field: str = "custom_usdc_wallet_address"
    frappe_supplier_wallet_verified_field: str = "custom_usdc_wallet_verified"
    frappe_invoice_payee_field: str | None = None
    frappe_company: str | None = None
    frappe_paid_from_account: str | None = None
    frappe_paid_to_account: str | None = None
    frappe_mode_of_payment: str | None = None
    frappe_settlement_currency: str | None = None
    frappe_company_currency: str | None = None
    frappe_invoice_currency: str | None = None
    frappe_source_exchange_rate: Decimal | None = None
    frappe_target_exchange_rate: Decimal | None = None
    frappe_fee_account: str | None = None
    frappe_cost_center: str | None = None
    frappe_fee_currency: str | None = None
    # The time zone in ERPNext's System Settings. Unset, entries use this server's calendar day.
    frappe_time_zone: str | None = None

    @property
    def settlement_currency(self) -> str:
        """Currency transferred on chain. Only USDC is implemented in this MVP."""
        return "USDC"

    @property
    def settlement_to_invoice_rate(self) -> Decimal:
        """Company-currency units per USDC, used to compare the ERP payable with the settlement."""
        return self.frappe_source_exchange_rate or Decimal(1)

    @property
    def max_invoice_units(self) -> int:
        return int(self.max_invoice_usdc * Decimal(1_000_000))

    @property
    def max_supplier_week_units(self) -> int:
        amount = self.max_supplier_week_usdc
        return self.max_invoice_units if amount is None else int(amount * Decimal(1_000_000))

    @property
    def max_day_units(self) -> int:
        amount = self.max_day_usdc
        return 5 * self.max_invoice_units if amount is None else int(amount * Decimal(1_000_000))

    @property
    def second_approver_from_units(self) -> int | None:
        amount = self.second_approver_from_usdc
        return None if amount is None else int(amount * Decimal(1_000_000))

    @property
    def min_reserve_units(self) -> int:
        return int(self.min_reserve_usdc * Decimal(1_000_000))

    @property
    def circle_ready(self) -> bool:
        required = (
            self.circle_api_key,
            self.circle_entity_secret,
            self.circle_wallet_id,
            self.circle_wallet_address,
            self.circle_guard_address,
        )
        return all(value and value.strip() for value in required) and self.policy_signing_configured

    @property
    def planner_configured(self) -> bool:
        """True when a deliberating planner could actually be called."""
        return bool(self.decision_layer == "dual_process" and self.planner_base_url and self.planner_model)

    @property
    def local_payment_ready(self) -> bool:
        required = (
            self.local_payment_private_key,
            self.local_payment_guard_address,
            self.local_payment_rpc_url,
        )
        return all(value and str(value).strip() for value in required)

    @property
    def frappe_accounting_ready(self) -> bool:
        required = (
            self.frappe_url,
            self.frappe_api_key,
            self.frappe_api_secret,
            self.frappe_company,
            self.frappe_paid_from_account,
            self.frappe_paid_to_account,
            self.frappe_mode_of_payment,
            self.frappe_settlement_currency,
            self.frappe_company_currency,
            self.frappe_invoice_currency,
            self.frappe_source_exchange_rate,
            self.frappe_target_exchange_rate,
            self.frappe_fee_account,
            self.frappe_fee_currency,
            self.frappe_cost_center,
        )
        if not all(value is not None and value != "" for value in required):
            return False
        rates = (self.frappe_source_exchange_rate, self.frappe_target_exchange_rate)
        if not all(rate is not None and rate > 0 for rate in rates):
            return False
        # The payable account and the fee account must be in the company currency, otherwise
        # ERPNext rejects the deduction row or the entry cannot balance.
        return (
            (self.frappe_target_currency or self.frappe_company_currency or "").upper()
            == (self.frappe_company_currency or "").upper()
            and (self.frappe_invoice_currency or "").upper() == (self.frappe_company_currency or "").upper()
            and (self.frappe_fee_currency or "").upper() == (self.frappe_company_currency or "").upper()
        )

    @property
    def frappe_target_currency(self) -> str | None:
        """Payable account currency; pinned to the company currency by design."""
        return self.frappe_company_currency


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    # Checked against the process environment before Settings parses it. Pydantic's
    # ValidationError prints the input mapping, which would echo the credential in the message it
    # was meant to withhold, so the hosted profile fails with a plain RuntimeError instead.
    violation = _hosted_violation(
        {
            "hosted_demo": _env_flag(os.environ.get("HOSTED_DEMO")),
            "payment_provider": os.environ.get("PAYMENT_PROVIDER") or "mock",
            "accounting_provider": os.environ.get("ACCOUNTING_PROVIDER") or "mock",
            "screening_provider": os.environ.get("SCREENING_PROVIDER") or "fixture",
            "arc_network": os.environ.get("ARC_NETWORK") or "testnet",
            **{name: os.environ.get(name.upper()) for name in hosted_forbidden_fields()},
        }
    )
    if violation:
        raise RuntimeError(violation)
    from pydantic import ValidationError

    try:
        return Settings()
    except ValidationError as exc:
        # The library's own message prints the input mapping, which holds keys and secrets. Keep
        # only which setting failed and why, never a value.
        reasons = "; ".join(
            (".".join(str(part) for part in error.get("loc", ())) + ": " if error.get("loc") else "")
            + str(error.get("msg", "invalid value")).removeprefix("Value error, ")
            for error in exc.errors(include_input=False, include_url=False)
        )
        raise RuntimeError(f"Invalid configuration: {reasons}") from None
