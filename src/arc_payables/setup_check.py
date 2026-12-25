"""What a deployment still needs, in the operator's words.

Configuration lives in environment variables, and a missing one is usually discovered at the moment a
payment is refused. This turns the facts the servers already decide on into a list a person can read:
every setting that matters, whether it is set, and what stops working without it.

Two rules hold here. A secret is reported as set or missing and never in full, and a URL is reported
as its host with the path removed, because the RPC endpoints handed out by Arc's tooling carry a
token in the path and a setup screen is a bad place to leak one.

The live probes are deliberately separate from the inventory. Reading the inventory is free and
offline; probing the ledger or the chain reaches the world and can fail for reasons that are not
configuration at all.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

MAX_DISPLAY = 80


@dataclass(frozen=True)
class Requirement:
    """One setting and the consequence of not having it."""

    env: str
    attribute: str
    breaks: str
    kind: str = "text"
    """``text``, ``number``, ``bool``, ``url`` or ``secret``. Only ``url`` and ``secret`` are ever
    hidden, and they are hidden because they routinely carry a credential."""

    demo_default: Any = None
    """The value shipped as a demo example. Flagged rather than treated as a mistake."""

    required: bool = True
    """False when the selected providers make this unnecessary. A missing optional value is shown,
    because an operator should see it, but it does not make the deployment incomplete."""


@dataclass(frozen=True)
class Group:
    name: str
    summary: str
    requirements: tuple[Requirement, ...]


def _present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def _state(requirement: Requirement, value: Any) -> str:
    if requirement.kind == "secret":
        if _present(value):
            return "set"
        return "missing" if requirement.required else "not_needed"
    if not _present(value):
        return "missing" if requirement.required else "not_needed"
    if requirement.demo_default is not None and str(value) == str(requirement.demo_default):
        return "demo_default"
    return "set"


def _display(requirement: Requirement, value: Any) -> Any:
    if requirement.kind == "secret" or not _present(value):
        return None
    if requirement.kind == "url":
        parts = urlsplit(str(value))
        return f"{parts.scheme}://{parts.netloc}/" if parts.netloc else "<unparseable url>"
    return str(value)[:MAX_DISPLAY]


def _rows(group: Group, settings: Any) -> list[dict[str, Any]]:
    rows = []
    for requirement in group.requirements:
        value = getattr(settings, requirement.attribute, None)
        if (
            requirement.env == "AUTH_MODE"
            and value == "demo"
            and (settings.payment_provider != "mock" or settings.accounting_provider != "mock")
        ):
            value = None  # Demo credentials cannot open an external-provider deployment.
        state = _state(requirement, value)
        if requirement.env == "APPROVAL_TOKEN" and state == "not_needed" and settings.auth_mode != "oidc":
            # Not required to start, but without it no escalated invoice can be approved: say so
            # rather than calling it not needed.
            state = "off"
        rows.append(
            {
                "env": requirement.env,
                "state": state,
                "value": _display(requirement, value),
                "breaks": requirement.breaks,
            }
        )
    return rows


def _accounting_group(settings: Any) -> Group:
    if settings.accounting_provider == "frappe":
        return Group(
            "Accounting (ERPNext)",
            "Where invoices and suppliers come from, and where payments are booked.",
            (
                Requirement("ACCOUNTING_PROVIDER", "accounting_provider", "Example invoices would be used."),
                Requirement(
                    "FRAPPE_URL", "frappe_url", "No invoices can be read and no payments can be booked.", kind="url"
                ),
                Requirement("FRAPPE_API_KEY", "frappe_api_key", "ERPNext cannot be reached.", kind="secret"),
                Requirement("FRAPPE_API_SECRET", "frappe_api_secret", "ERPNext cannot be reached.", kind="secret"),
                Requirement("FRAPPE_COMPANY", "frappe_company", "Payments cannot be booked."),
                Requirement("FRAPPE_PAID_FROM_ACCOUNT", "frappe_paid_from_account", "Payments cannot be booked."),
                Requirement("FRAPPE_PAID_TO_ACCOUNT", "frappe_paid_to_account", "Payments cannot be booked."),
                Requirement(
                    "FRAPPE_MODE_OF_PAYMENT", "frappe_mode_of_payment", "ERPNext does not accept the payment entry."
                ),
                Requirement("FRAPPE_FEE_ACCOUNT", "frappe_fee_account", "The network fee cannot be booked."),
                Requirement("FRAPPE_COST_CENTER", "frappe_cost_center", "The network fee cannot be booked."),
                Requirement(
                    "FRAPPE_SETTLEMENT_CURRENCY",
                    "frappe_settlement_currency",
                    "Payments cannot be booked.",
                ),
                Requirement(
                    "FRAPPE_COMPANY_CURRENCY",
                    "frappe_company_currency",
                    "Payments cannot be booked.",
                ),
                Requirement(
                    "FRAPPE_INVOICE_CURRENCY",
                    "frappe_invoice_currency",
                    "Only invoices in the default currency are accepted.",
                ),
                Requirement("FRAPPE_FEE_CURRENCY", "frappe_fee_currency", "The network fee cannot be booked."),
                Requirement(
                    "FRAPPE_SOURCE_EXCHANGE_RATE",
                    "frappe_source_exchange_rate",
                    "Payments cannot be booked.",
                ),
                Requirement("FRAPPE_TARGET_EXCHANGE_RATE", "frappe_target_exchange_rate", "Payments cannot be booked."),
            ),
        )
    if settings.accounting_provider == "mock":
        return Group(
            "Accounting (simulated)",
            "Example data. Nothing to set up.",
            (Requirement("ACCOUNTING_PROVIDER", "accounting_provider", "Invoices would be read from ERPNext."),),
        )
    return Group(
        f"Accounting ({settings.accounting_provider})",
        "A connector you installed. Its own documentation lists its settings.",
        (Requirement("ACCOUNTING_PROVIDER", "accounting_provider", "Example invoices would be used."),),
    )


def _settlement_group(settings: Any) -> Group:
    backend = (getattr(settings, "signer_backend", "env") or "env").lower()
    if backend == "pkcs11":
        return Group(
            "Payments (signing key on a hardware device)",
            "The key stays on the PKCS#11 device and cannot be copied. SoftHSM2 is for testing only.",
            (
                Requirement("SIGNER_BACKEND", "signer_backend", "The key would be read from the settings instead."),
                Requirement(
                    "PKCS11_LIB_PATH",
                    "pkcs11_lib_path",
                    "The device cannot be reached.",
                ),
                Requirement(
                    "PKCS11_SLOT",
                    "pkcs11_slot",
                    "With several devices, it is not clear which one to use.",
                    required=False,
                ),
                Requirement("PKCS11_KEY_LABEL", "pkcs11_key_label", "Nothing can be paid."),
                Requirement("PKCS11_KEY_ID_HEX", "pkcs11_key_id_hex", "The key cannot be found on the device."),
                Requirement(
                    "PKCS11_USER_PIN",
                    "pkcs11_user_pin",
                    "The device cannot be unlocked.",
                    kind="secret",
                ),
                Requirement(
                    "PERMIT_SIGNING_ADDRESS",
                    "permit_signing_address",
                    "A wrong key would not be noticed at the start.",
                    required=False,
                ),
            ),
        )
    common = (
        Requirement(
            "PERMIT_SIGNING_PRIVATE_KEY",
            "permit_signing_private_key",
            "Nothing can be paid.",
            kind="secret",
        ),
        Requirement(
            "PERMIT_SIGNING_ADDRESS",
            "permit_signing_address",
            "A wrong key would not be noticed at the start.",
            required=False,
        ),
    )
    if settings.payment_provider == "circle":
        return Group(
            "Payments (Circle wallet)",
            "Circle keeps the key of the wallet you pay from.",
            (
                Requirement("PAYMENT_PROVIDER", "payment_provider", "Circle would not be used."),
                Requirement("CIRCLE_API_KEY", "circle_api_key", "Circle cannot be reached.", kind="secret"),
                Requirement(
                    "CIRCLE_ENTITY_SECRET",
                    "circle_entity_secret",
                    "Circle refuses to send payments.",
                    kind="secret",
                ),
                Requirement("CIRCLE_WALLET_ID", "circle_wallet_id", "It is not clear which wallet to pay from."),
                Requirement(
                    "CIRCLE_WALLET_ADDRESS",
                    "circle_wallet_address",
                    "It is not clear which wallet to pay from.",
                ),
                Requirement(
                    "CIRCLE_GUARD_ADDRESS",
                    "circle_guard_address",
                    "Nothing can be paid.",
                ),
                Requirement(
                    "CIRCLE_RPC_URL",
                    "circle_rpc_url",
                    "Payments cannot be confirmed.",
                    kind="url",
                ),
                *common,
            ),
        )
    if settings.payment_provider == "local":
        return Group(
            "Payments (key on this server)",
            f"The key of the wallet you pay from is on this server. Network: {settings.network.label}.",
            (
                Requirement("PAYMENT_PROVIDER", "payment_provider", "Payments would be simulated."),
                Requirement(
                    "LOCAL_PAYMENT_PRIVATE_KEY",
                    "local_payment_private_key",
                    "Nothing can be paid.",
                    kind="secret",
                ),
                Requirement(
                    "LOCAL_PAYMENT_GUARD_ADDRESS",
                    "local_payment_guard_address",
                    "Nothing can be paid.",
                ),
                Requirement(
                    "LOCAL_PAYMENT_RPC_URL",
                    "local_payment_rpc_url",
                    "Payments cannot be sent or confirmed.",
                    kind="url",
                ),
                *common,
            ),
        )
    return Group(
        "Payments (simulated)",
        "No money moves. Nothing to set up.",
        (
            Requirement(
                "PAYMENT_PROVIDER",
                "payment_provider",
                "Payments are simulated.",
            ),
        ),
    )


def _screening_group(settings: Any) -> Group:
    if settings.screening_provider == "opensanctions":
        return Group(
            "Screening (OpenSanctions)",
            "Checks suppliers against public lists of sanctioned people and companies, and of politicians.",
            (
                Requirement("SCREENING_PROVIDER", "screening_provider", "Suppliers are not checked."),
                Requirement(
                    "OPENSANCTIONS_API_KEY",
                    "opensanctions_api_key",
                    "Every invoice needs a reviewer.",
                    kind="secret",
                ),
                Requirement("OPENSANCTIONS_DATASET", "opensanctions_dataset", "The default lists are used."),
                Requirement(
                    "SCREENING_MEDIUM_TIER_HANDLING",
                    "screening_medium_tier_handling",
                    "An unclear result needs a reviewer.",
                ),
            ),
        )
    return Group(
        "Screening (not connected)",
        "Suppliers are not checked against real sanctions lists. Connect OpenSanctions before you pay real invoices.",
        (Requirement("SCREENING_PROVIDER", "screening_provider", "Suppliers are not checked."),),
    )


def _limits_group(settings: Any) -> Group:
    return Group(
        "Limits",
        "What can be paid without a reviewer. The payment contract has its own limits."
        + (
            " Without single sign-on, reviewers type their own name, so one person could approve twice."
            if settings.second_approver_from_usdc is not None and settings.auth_mode != "oidc"
            else ""
        ),
        (
            Requirement(
                "MAX_INVOICE_USDC",
                "max_invoice_usdc",
                "Nothing is paid automatically.",
                kind="number",
                demo_default="1000",
            ),
            Requirement(
                "MAX_SUPPLIER_WEEK_USDC",
                "max_supplier_week_usdc",
                "One supplier gets at most MAX_INVOICE_USDC in 7 days without a reviewer.",
                kind="number",
                required=False,
            ),
            Requirement(
                "MAX_DAY_USDC",
                "max_day_usdc",
                "At most five times MAX_INVOICE_USDC goes out in 24 hours without a reviewer.",
                kind="number",
                required=False,
            ),
            Requirement(
                "MIN_RESERVE_USDC",
                "min_reserve_usdc",
                "No money is kept back.",
                kind="number",
                demo_default="2000",
            ),
            Requirement(
                "SECOND_APPROVER_FROM_USDC",
                "second_approver_from_usdc",
                "One reviewer is enough for any amount.",
                kind="number",
                required=False,
            ),
            Requirement(
                "PAYMENT_DUE_WINDOW_DAYS",
                "payment_due_window_days",
                "The default number of days is used.",
                kind="number",
            ),
            Requirement(
                "PERMIT_LIFETIME_SECONDS",
                "permit_lifetime_seconds",
                "The default time is used.",
                kind="number",
            ),
            Requirement(
                "DISCOUNT_MIN_PERCENT",
                "discount_min_percent",
                "Every discount for paying early counts.",
                kind="number",
            ),
        ),
    )


def _access_group(settings: Any) -> Group:
    external = settings.payment_provider != "mock" or settings.accounting_provider != "mock"
    mode = getattr(settings, "auth_mode", "demo")
    if mode == "oidc":
        return Group(
            "Access",
            "Everyone signs in with their own account and a second factor.",
            (
                Requirement(
                    "AUTH_MODE",
                    "auth_mode",
                    "Real payment and accounting systems cannot be connected.",
                ),
                Requirement("OIDC_ISSUER", "oidc_issuer", "Nobody can sign in.", kind="url"),
                Requirement("OIDC_CLIENT_ID", "oidc_client_id", "Nobody can sign in."),
                Requirement(
                    "OIDC_REDIRECT_URI",
                    "oidc_redirect_uri",
                    "Nobody can sign in.",
                    kind="url",
                ),
                Requirement(
                    "OIDC_SUBJECT_ROLES", "oidc_subject_roles", "Nobody has permission to do anything.", kind="secret"
                ),
                Requirement("OIDC_MFA_CLAIM", "oidc_mfa_claim", "The second factor cannot be checked."),
                Requirement("OIDC_MFA_VALUES", "oidc_mfa_values", "The second factor cannot be checked."),
                Requirement(
                    "OIDC_CLIENT_SECRET",
                    "oidc_client_secret",
                    "Only needed if your sign-in provider asks for it.",
                    kind="secret",
                    required=False,
                ),
            ),
        )
    external = external or mode == "testnet_tokens"
    return Group(
        "Access",
        "Everyone shares the same keys. For the demo and testnet only.",
        (
            Requirement(
                "AUTH_MODE",
                "auth_mode",
                "Real payment and accounting systems cannot be connected.",
            ),
            Requirement(
                "API_KEY",
                "api_key",
                "Does not start with a real payment or accounting system.",
                kind="secret",
                required=external,
            ),
            Requirement(
                "APPROVAL_TOKEN",
                "approval_token",
                "Reviewers cannot accept anything.",
                kind="secret",
                required=external,
            ),
        ),
    )


def _decision_group(settings: Any) -> Group:
    layer = Requirement("DECISION_LAYER", "decision_layer", "The default is used.")
    if settings.decision_layer == "dual_process":
        return Group(
            "Language model",
            "It can change the pay order or hold an invoice back. It cannot approve a payment.",
            (
                layer,
                Requirement(
                    "PLANNER_BASE_URL",
                    "planner_base_url",
                    "The model is not used.",
                    kind="url",
                ),
                Requirement("PLANNER_MODEL", "planner_model", "The model is not used."),
                Requirement(
                    "PLANNER_API_KEY",
                    "planner_api_key",
                    "The model is called without a key.",
                    kind="secret",
                ),
            ),
        )
    return Group(
        "Language model (off)",
        "Not used. Fixed rules decide.",
        (layer,),
    )


def _worker_group(settings: Any) -> Group:
    return Group(
        "Automatic runs and alerts",
        "What runs by itself, and where alerts are sent.",
        (
            Requirement(
                "WORKER_INTERVAL_SECONDS",
                "worker_interval_seconds",
                "The default interval is used.",
                kind="number",
            ),
            Requirement(
                "WORKER_AUTOPAY",
                "worker_autopay",
                "Nothing is paid automatically.",
                kind="bool",
            ),
            Requirement("WORKER_INTAKE", "worker_intake", "Invoices are imported automatically.", kind="bool"),
            Requirement(
                "WORKER_MAX_ACTIONS_PER_PASS",
                "worker_max_actions_per_pass",
                "The default is used.",
                kind="number",
            ),
            Requirement(
                "ALERT_WEBHOOK_URL",
                "alert_webhook_url",
                "Alerts are only shown here.",
                kind="url",
                required=False,
            ),
        ),
    )


def _database_group(settings: Any) -> Group:
    return Group(
        "Storage",
        "Where invoices, payments and the history are stored.",
        (Requirement("DATABASE_PATH", "database_path", "Nothing can be saved.", kind="text"),),
    )


def inventory(settings: Any) -> dict[str, Any]:
    """Every setting that matters, grouped, with what breaks without it and no secret values."""
    groups = [
        _database_group(settings),
        _access_group(settings),
        _accounting_group(settings),
        _settlement_group(settings),
        _screening_group(settings),
        _limits_group(settings),
        _decision_group(settings),
        _worker_group(settings),
    ]
    rendered = []
    missing: list[str] = []
    flagged: list[str] = []
    for group in groups:
        rows = _rows(group, settings)
        for requirement, row in zip(group.requirements, rows, strict=True):
            if row["state"] == "missing" and requirement.required:
                missing.append(row["env"])
            elif row["state"] == "demo_default":
                flagged.append(row["env"])
        rendered.append(
            {
                "name": group.name,
                "summary": group.summary,
                "complete": not any(
                    row["state"] == "missing" and requirement.required
                    for requirement, row in zip(group.requirements, rows, strict=True)
                ),
                "requirements": rows,
            }
        )
    return {
        "ready": not missing,
        "missing": missing,
        "demo_defaults": flagged,
        "groups": rendered,
    }


def live_checks(workflow: Any, settings: Any, *, rpc: Any | None = None) -> dict[str, Any]:
    """Probe what can only be confirmed against the world. Read-only; nothing is signed or sent."""
    from .verify_arc import provider_view, verify

    checks: list[dict[str, Any]] = []

    provider = workflow.payment_provider
    prober = getattr(provider, "verify_configuration", None)
    if prober is None:
        prober = getattr(provider, "assert_arc_network", None) or getattr(provider, "assert_arc_testnet", None)
    if prober is None:
        checks.append(
            {
                "name": "payment provider",
                "ok": True,
                "detail": "Payments are simulated. Nothing to check.",
            }
        )
    else:
        try:
            prober()
            checks.append(
                {
                    "name": "payment provider",
                    "ok": True,
                    "detail": (
                        "The wallet and the payment contract answered, and the signing key is the right one."
                        if settings.payment_provider == "circle"
                        else f"the configured RPC is {settings.network.label}"
                    ),
                }
            )
        except Exception as exc:
            checks.append({"name": "payment provider", "ok": False, "detail": f"{type(exc).__name__}: {exc}"[:200]})

    checks.append(_chain_check(settings, rpc=rpc, provider_view=provider_view, verify=verify))
    checks.append(_accounting_check(workflow, settings))

    return {"ok": all(check["ok"] for check in checks), "checks": checks}


def _chain_check(settings: Any, *, rpc: Any, provider_view: Any, verify: Any) -> dict[str, Any]:
    from .verify_arc import RpcClient

    try:
        view = provider_view(settings)
        # The caller can inject a client; a real one is built from the configured endpoint otherwise.
        rpc = rpc if rpc is not None else RpcClient(view.rpc_url)
        signer_address = (getattr(settings, "permit_signing_address", None) or "").strip() or None
        if signer_address is None and settings.permit_signing_private_key:
            from .security import EIP712PermitSigner

            signer_address = EIP712PermitSigner(settings.permit_signing_private_key).address
        ok, findings = verify(rpc, settings, signer_address=signer_address, view=view)
    except Exception as exc:
        return {"name": "arc testnet and guard", "ok": False, "detail": f"{type(exc).__name__}: {exc}"[:200]}
    # ``verify`` answers a bigger question than this screen asks: it reports readiness for a live
    # payment, which also depends on the inventory above. Here the question is only whether the
    # chain and the guard answered and matched, so a refusal is what fails and a caveat is a note.
    failures = [line for line in findings if line.startswith("FAIL")]
    notes = [line for line in findings if line.startswith("TODO")]
    if failures:
        detail = "; ".join(failures)
    elif notes:
        detail = "; ".join(notes)
    else:
        detail = f"All {len(findings)} checks passed."
    return {"name": "arc testnet and guard", "ok": not failures, "detail": detail, "findings": findings}


def _accounting_check(workflow: Any, settings: Any) -> dict[str, Any]:
    connector = workflow.accounting
    if settings.accounting_provider == "mock":
        return {
            "name": "accounting",
            "ok": True,
            "detail": "Example data. Nothing to check.",
        }
    probe = getattr(connector, "probe", None)
    if probe is None:
        return {"name": "accounting", "ok": True, "detail": "This connector has no test."}
    try:
        detail = probe()
    except Exception as exc:
        return {"name": "accounting", "ok": False, "detail": f"{type(exc).__name__}: {exc}"[:200]}
    return {"name": "accounting", "ok": True, "detail": str(detail)[:200]}
