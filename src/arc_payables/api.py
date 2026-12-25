from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import sys
import threading
import time
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from . import __version__
from .attention import build_attention
from .audit_log import AmbiguousReference, list_payments, payment_report, verify_payment
from .auth import MUTATIONS, OIDCAuth, mount_auth
from .auth import fail as auth_fail
from .circle_adapter import (
    CircleAdapterError,
    CircleNotificationKeys,
    CircleNotificationKeyUnavailable,
    verify_notification_signature,
)
from .deliberation import build_order_planner
from .domain import InvoiceLine, InvoiceRecord, WorkflowState, usdc_to_units
from .evm import contract_problem
from .forecast import build_forecast
from .local_payment import LocalPaymentError
from .metrics import collect, render
from .monitoring import rescreen_suppliers, supplier_risk_overview
from .prioritisation import PaymentPrioritiser
from .request_limit import RequestSizeLimit
from .runtime import build_workflow
from .service import WorkflowError
from .settings import Settings, get_settings
from .setup_check import inventory, live_checks
from .store import SQLiteEvidenceStore

ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")
HASH_RE = re.compile(r"^(?:0x)?[a-fA-F0-9]{64}$")

webhook_log = logging.getLogger("arc_payables.webhook")
logger = logging.getLogger("arc_payables.api")

#: The only notification types this receiver acts on. An unrecognised type is recorded and ignored:
#: a notification must never change local state because it was not understood.
CIRCLE_WEBHOOK_EVENTS = frozenset({"TRANSACTION_CONFIRMED", "TRANSACTION_FAILED"})

#: Payment states a notification may name. A settled or failed payment is not pending, so a
#: notification about one is unmatched rather than tied to an operation.
CIRCLE_WEBHOOK_PENDING_STATES = frozenset(
    {WorkflowState.AUTHORIZED.value, WorkflowState.SUBMITTED.value, WorkflowState.NEEDS_RECONCILIATION.value}
)


def _webhook_error(status_code: int, code: str, message: str) -> JSONResponse:
    """The webhook error shape. It never echoes the body, a header, a key or a signature."""
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": message}})


def _circle_notification_fields(body: Any) -> tuple[str, str | None, str | None] | None:
    """Type, notification id and provider operation id from the assumed Circle envelope.

    Circle's live envelope is unverified here, so this reads one documented shape: a
    ``notificationType``, an optional ``notificationId`` and an optional ``transaction.id``. Any
    other shape is a malformed notification. None of these values is trusted; the signature over
    the raw bytes is what makes the request authentic.
    """
    if not isinstance(body, dict):
        return None
    event_type = body.get("notificationType")
    if not isinstance(event_type, str) or not event_type.strip():
        return None
    notification_id = body.get("notificationId")
    if not isinstance(notification_id, str) or not notification_id.strip():
        notification_id = None
    transaction = body.get("transaction")
    transaction_id = None
    if isinstance(transaction, dict):
        candidate = transaction.get("id")
        if isinstance(candidate, str) and candidate.strip():
            transaction_id = candidate.strip()
    return event_type.strip(), notification_id, transaction_id


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class InvoiceLineInput(StrictModel):
    item_code: str = Field(min_length=1, max_length=140)
    quantity: Decimal = Field(gt=0, max_digits=18, decimal_places=6)
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=6)
    purchase_order_line_id: str | None = Field(default=None, max_length=140)
    receipt_line_ids: list[str] = Field(default_factory=list, max_length=20)


class InvoiceCreateInput(StrictModel):
    supplier_id: str = Field(min_length=1, max_length=140)
    invoice_number: str = Field(min_length=1, max_length=140)
    invoice_date: date
    due_date: date
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=6)
    currency: str = Field(default="USDC", min_length=3, max_length=10)
    invoice_payee_address: str | None = Field(default=None, max_length=42)
    lines: list[InvoiceLineInput] = Field(default_factory=list, max_length=100)
    purchase_invoice_id: str | None = Field(default=None, max_length=140)
    purchase_order_ids: list[str] = Field(default_factory=list, max_length=20)
    receipt_ids: list[str] = Field(default_factory=list, max_length=20)
    discount_percent: Decimal | None = Field(default=None, gt=0, le=100, max_digits=5, decimal_places=2)
    discount_deadline: date | None = None
    payment_terms: str | None = Field(default=None, max_length=500)
    source_document_hash: str | None = Field(default=None, max_length=66)
    untrusted_text: str | None = Field(default=None, max_length=20000, exclude=True)

    @field_validator("invoice_payee_address")
    @classmethod
    def valid_address(cls, value: str | None) -> str | None:
        if value is not None and not ADDRESS_RE.fullmatch(value):
            raise ValueError("must be a 20-byte hex address")
        return value

    @field_validator("currency")
    @classmethod
    def normalize_currency(cls, value: str) -> str:
        value = value.upper()
        if not value.isalpha():
            raise ValueError("currency must contain letters only")
        return value

    @field_validator("source_document_hash")
    @classmethod
    def valid_document_hash(cls, value: str | None) -> str | None:
        if value and not HASH_RE.fullmatch(value):
            raise ValueError("must be a SHA-256 hash")
        return value


class InvoiceUploadInput(StrictModel):
    document_content: str = Field(min_length=1, max_length=200000, exclude=True)
    supplier_id: str = Field(min_length=1, max_length=140)
    invoice_number: str = Field(min_length=1, max_length=140)
    invoice_date: date
    due_date: date
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=6)
    currency: str = Field(default="USDC", min_length=3, max_length=10)
    invoice_payee_address: str | None = Field(default=None, max_length=42)
    lines: list[InvoiceLineInput] = Field(default_factory=list, max_length=100)
    purchase_invoice_id: str | None = Field(default=None, max_length=140)
    purchase_order_ids: list[str] = Field(default_factory=list, max_length=20)
    receipt_ids: list[str] = Field(default_factory=list, max_length=20)
    payment_terms: str | None = Field(default=None, max_length=500)
    content_type: str = Field(default="text/plain", max_length=50)

    @field_validator("invoice_payee_address")
    @classmethod
    def valid_address(cls, value: str | None) -> str | None:
        if value is not None and not ADDRESS_RE.fullmatch(value):
            raise ValueError("must be a 20-byte hex address")
        return value

    @field_validator("currency")
    @classmethod
    def normalize_currency(cls, value: str) -> str:
        value = value.upper()
        if not value.isalpha():
            raise ValueError("currency must contain letters only")
        return value


class InvoiceImportInput(StrictModel):
    external_invoice_id: str = Field(min_length=1, max_length=140)


class CSVImportInput(StrictModel):
    # Not trimmed like other text: a problem is reported with the line it has in the file.
    content: Annotated[str, StringConstraints(strip_whitespace=False, min_length=1, max_length=200_000)]
    #: From the check of the same file. With it the file is imported, if the check would still say the same.
    plan_id: str | None = Field(default=None, max_length=64)


class InvoiceLinkInput(StrictModel):
    purchase_invoice_id: str = Field(min_length=1, max_length=140)
    reviewer: str | None = Field(default=None, min_length=1, max_length=120)
    note: str | None = Field(default=None, max_length=1000)


class ApprovalInput(StrictModel):
    reviewer: str | None = Field(default=None, min_length=1, max_length=120)
    approved: bool
    note: str = Field(min_length=1, max_length=1000)
    acknowledged_checks: list[str] = Field(default_factory=list, max_length=30)
    review_hash: str | None = Field(
        default=None,
        max_length=66,
        description="`decision.review_hash` of the result you looked at. If the invoice, the supplier, the wallet or "
        "the screening changed since, the answer is 409 `result_changed` and nothing is approved. Without it, the "
        "approval counts for the newest result, whatever that is.",
    )
    evidence_hash: str | None = Field(
        default=None,
        max_length=66,
        description="`decision.evidence_hash` of the result you looked at. Like `review_hash`, but a changed balance "
        "counts too. Send it when you accept `cash_reserve`.",
    )


class PaymentInput(StrictModel):
    review_hash: str | None = Field(
        default=None,
        max_length=66,
        description="`decision.review_hash` of the result you looked at. If the amount, the supplier or the wallet "
        "changed since, the answer is 409 `result_changed` and nothing is paid. Without it, the newest result is paid.",
    )
    evidence_hash: str | None = Field(
        default=None,
        max_length=66,
        description="`decision.evidence_hash` of the result you looked at. Like `review_hash`, but a changed balance "
        "counts too. For results from before `review_hash` existed.",
    )


class ReopenInput(StrictModel):
    reviewer: str | None = Field(default=None, min_length=1, max_length=120)
    note: str = Field(min_length=1, max_length=1000)


class BookedByHandInput(StrictModel):
    entry_id: str = Field(
        min_length=1, max_length=140, pattern=r"\S", description="The number of the entry in the accounting system."
    )


class AllowPaymentsInput(StrictModel):
    reviewer: str | None = Field(default=None, min_length=1, max_length=120)


class RestoreDrillInput(StrictModel):
    backup: str = Field(min_length=1, max_length=200)


class APIError(BaseModel):
    code: str
    message: str


def create_app(
    settings: Settings | None = None,
    store: SQLiteEvidenceStore | None = None,
    accounting=None,
    payment_provider=None,
    signer=None,
    oidc_client=None,
    converter=None,
    webhook_key_resolver=None,
) -> FastAPI:
    settings = settings or get_settings()
    workflow = build_workflow(
        settings,
        store=store,
        accounting=accounting,
        payment_provider=payment_provider,
        signer=signer,
        converter=converter,
    )
    store = workflow.store
    accounting = workflow.accounting
    payment_provider = workflow.payment_provider

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description=(
            "Evidence-gated AP workflow. Invoice text and payee fields are untrusted; "
            "only a trusted Supplier record can supply the payment destination."
        ),
    )
    app.state.workflow = workflow
    app.state.settings = settings
    app.state.store = store

    webhook_keys = webhook_key_resolver
    webhook_lookup_lock = asyncio.Lock()
    webhook_lookup_state: dict[str, Any] = {"window_start": time.monotonic(), "ids": set()}
    if webhook_keys is None and settings.payment_provider == "circle":
        webhook_keys = CircleNotificationKeys(
            settings.circle_api_base_url,
            settings.circle_api_key,
            cache_seconds=settings.circle_webhook_key_cache_seconds,
        ).public_key

    # The operator console: static files, no build step. Serving the shell needs no key because it
    # contains no data; every request it makes is authenticated like any other API call.
    web_dir = Path(__file__).resolve().parent / "web"
    if web_dir.is_dir():
        app.mount("/console", StaticFiles(directory=web_dir, html=True), name="console")

        @app.get("/", include_in_schema=False)
        @app.get("/app", include_in_schema=False)
        @app.get("/app/", include_in_schema=False)
        async def redirect_to_console():
            return RedirectResponse(url="/console/", status_code=307)

    from .mock_adapters import MockAccountingConnector, MockPaymentProvider

    demo_allowed = (
        settings.payment_provider == "mock"
        and settings.accounting_provider == "mock"
        and isinstance(accounting, MockAccountingConnector)
        and isinstance(payment_provider, MockPaymentProvider)
    )
    # Everyone who opens the hosted demo sees the same records, so nobody's invoices belong there. A file is
    # checked within one request, which an outside screening service or planner could hold up for minutes.
    csv_import_allowed = (
        demo_allowed
        and not settings.hosted_demo
        and settings.screening_provider == "fixture"
        and settings.decision_layer != "dual_process"
    )
    csv_import_lock = threading.Lock()
    oidc = OIDCAuth(settings, store, oidc_client) if settings.auth_mode == "oidc" else None
    app.state.identity_auth = oidc
    mount_auth(app, oidc, settings.auth_mode if demo_allowed or settings.auth_mode != "demo" else "identity_required")

    # Added before the header policy below, which makes that one the outer layer: a refusal gets its headers too.
    app.add_middleware(RequestSizeLimit)

    @app.middleware("http")
    async def identity_cache_policy(request: Request, call_next):
        response = await call_next(request)
        if settings.auth_mode == "oidc" or request.url.path.startswith("/auth/"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def require_api_key(
        request: Request,
        x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
    ) -> None:
        # Header only: a key in a URL ends up in access logs, proxy logs and browser history.
        presented = x_api_key
        if oidc is not None:
            permission = "read" if request.method in {"GET", "HEAD"} else MUTATIONS.get(request.scope["route"].name)
            if permission is None:
                raise auth_fail(403, "forbidden")
            actor = oidc.authorize(request, permission)
            if request.method == "POST" and request.path_params.get("invoice_id"):
                try:
                    store.record_identity_action(
                        request.path_params["invoice_id"], request.scope["route"].name, actor.record()
                    )
                except Exception as exc:
                    raise auth_fail(503, "oidc_unavailable") from exc
            return
        if settings.auth_mode == "demo" and not demo_allowed:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "api_auth_not_configured",
                    "message": "External providers require individual identity (AUTH_MODE=oidc) or an explicit testnet-token deployment (AUTH_MODE=testnet_tokens with API_KEY and APPROVAL_TOKEN). AUTH_MODE=demo only opens the mock adapters.",
                },
            )
        if settings.auth_mode == "testnet_tokens" and not settings.api_key:
            raise HTTPException(
                status_code=503,
                detail={"code": "api_auth_not_configured", "message": "API_KEY is not set, so nobody can sign in."},
            )
        if settings.api_key and (
            not presented or not hmac.compare_digest(presented.encode(), settings.api_key.encode())
        ):
            raise HTTPException(
                status_code=401, detail={"code": "unauthorized", "message": "The API key is missing or wrong."}
            )

    def require_metrics_access(
        request: Request,
        x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        """Dedicated read-only scrape credential, never a staff/approval credential."""
        credential = settings.metrics_api_key if oidc is not None else settings.api_key
        presented = x_api_key
        if not presented and authorization and authorization.lower().startswith("bearer "):
            presented = authorization[7:].strip()
        if credential and presented and hmac.compare_digest(presented.encode(), credential.encode()):
            return
        require_api_key(request, x_api_key)

    def require_human_approval_token(
        request: Request,
        x_approval_token: Annotated[str | None, Header(alias="X-Approval-Token")] = None,
    ) -> None:
        if oidc is not None:
            # Endpoint permission was checked already. A distinct approver identity,
            # not a shared credential or client-declared reviewer, authorizes approval.
            return
        if not settings.approval_token:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "human_approval_not_configured",
                    "message": "Approvals are off. Set APPROVAL_TOKEN to turn them on.",
                },
            )
        if not x_approval_token or not hmac.compare_digest(x_approval_token.encode(), settings.approval_token.encode()):
            raise HTTPException(
                status_code=401,
                detail={"code": "unauthorized", "message": "The approval token is missing or wrong."},
            )

    def reviewer(request: Request, supplied: str | None) -> str:
        if oidc is not None:
            if supplied is not None:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "code": "reviewer_managed",
                        "message": "The reviewer is the person who is signed in. Leave the reviewer name out.",
                    },
                )
            return request.state.identity.id
        if not supplied:
            raise HTTPException(
                status_code=422,
                detail={"code": "reviewer_required", "message": "Enter the name of the reviewer."},
            )
        return supplied

    def validate_idempotency_key(value: str) -> str:
        try:
            parsed = uuid.UUID(value)
        except (ValueError, TypeError, AttributeError) as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_idempotency_key", "message": "Idempotency-Key must be a UUID v4."},
            ) from exc
        if parsed.version != 4:
            raise HTTPException(
                status_code=422,
                detail={"code": "invalid_idempotency_key", "message": "Idempotency-Key must be a UUID v4."},
            )
        return str(parsed)

    @app.exception_handler(WorkflowError)
    async def workflow_error_handler(request: Request, exc: WorkflowError):
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": str(exc)}})

    @app.exception_handler(CircleAdapterError)
    @app.exception_handler(LocalPaymentError)
    async def payment_provider_error_handler(request: Request, exc: Exception):
        # The provider's own words can name hosts and accounts, so they go to the log and not into the answer.
        logger.warning("%s %s: the payment provider failed: %s", request.method, request.url.path, exc)
        problem = contract_problem(exc)
        message = (
            f"Nothing can be paid: {problem}." if problem else "The payment provider could not be read. Try again."
        )
        return JSONResponse(
            status_code=503, content={"error": {"code": "payment_provider_unavailable", "message": message}}
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(request: Request, exc: RequestValidationError):
        # Do not echo request bodies: invoice/OCR text is untrusted and may contain PII.
        issues = [
            {
                "field": ".".join(str(part) for part in error.get("loc", ()) if part != "body"),
                "message": "invalid value",
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "invalid_request", "message": "Request validation failed.", "issues": issues}},
        )

    @app.get("/health", tags=["health"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/explanations.json", tags=["console"], include_in_schema=False)
    def explanations() -> JSONResponse:
        """Plain words for every code the system can return, in the backend's own words.

        The console fetches this once and renders the words beside the codes. Publishing the table
        means the pages can never drift from the behaviour: a check renamed without updating its
        explanation is caught by a test that walks the real vocabulary. CONCEPTS rides along for the
        same reason: the definitions of USDC, the guard, and the rest are written here rather than
        in the page, so the console carries no copy of its own to fall out of date.
        """
        from . import explain as plain_words

        return JSONResponse({name.lower(): getattr(plain_words, name) for name in plain_words.PUBLISHED})

    @app.get("/ready", tags=["health"])
    def ready() -> dict[str, Any]:
        db_ready = False
        try:
            db_ready = store.health()
        except Exception:
            pass
        provider_configured = settings.payment_provider == "mock" or (
            bool(settings.circle_ready) if settings.payment_provider == "circle" else bool(settings.local_payment_ready)
        )
        # Asked of the connector, not decided by its name, so a plug-in reports itself correctly. A
        # connector without a `configured` attribute is taken as configured; the mock never writes back.
        accounting_configured = settings.accounting_provider == "mock" or bool(getattr(accounting, "configured", True))
        try:
            check = getattr(accounting, "writeback_blocker", None)
            writeback_ready = settings.accounting_provider != "mock" and (check() if check else None) is None
        except Exception:
            writeback_ready = False
        identity_ready = (
            oidc is not None
            or (settings.auth_mode == "demo" and demo_allowed)
            or (settings.auth_mode == "testnet_tokens" and bool(settings.api_key))
        )
        ready_value = db_ready and provider_configured and accounting_configured and identity_ready
        response = {
            "status": "ready" if ready_value else "not_ready",
            "database": db_ready,
            "identity_configured": identity_ready,
            "payment_provider_configured": provider_configured,
            "accounting_connector_configured": accounting_configured,
            "live_erp_writeback_enabled": writeback_ready,
            "chain_id": settings.network.chain_id if settings.payment_provider in {"circle", "local"} else None,
        }
        if not ready_value:
            raise HTTPException(status_code=503, detail=response)
        return response

    @app.get("/metrics", tags=["health"], dependencies=[Depends(require_metrics_access)])
    def metrics() -> PlainTextResponse:
        """Prometheus scrape target. Numbers about the money, not the money itself."""
        return PlainTextResponse(
            render(collect(workflow)),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.get("/attention", tags=["health"], dependencies=[Depends(require_api_key)])
    def attention() -> dict[str, Any]:
        """Everything waiting on a person, and the alerts the last pass raised.

        Read-only. It reads the same snapshot the metrics are rendered from, so this view and a
        scraper cannot disagree about what is wrong. Nothing here resolves anything: acting on an
        item still goes through the same approval or reconciliation path as by hand.
        """
        from .cases import add_case_summaries

        return add_case_summaries(workflow, build_attention(workflow))

    def signed_in(request: Request) -> dict[str, Any] | None:
        """Who sent this request, for the history. A shared token names nobody."""
        return request.state.identity.record() if oidc else None

    def person(actor: dict[str, Any]) -> str:
        return str((actor.get("reviewer_identity") or {}).get("subject") or actor["reviewer"])

    @app.get("/setup", tags=["health"], dependencies=[Depends(require_api_key)])
    def setup() -> dict[str, Any]:
        """What this deployment still needs, and what stops working without it.

        Offline and free. A secret is reported as set or missing and never in full, and a URL is
        reported as its host with the path removed, because the RPC endpoints handed out with this
        project carry a token in the path.
        """
        body = inventory(settings)
        simulated = settings.payment_provider == "mock" and settings.accounting_provider == "mock"
        body["deployment"] = {
            "hosted": settings.hosted_demo,
            "mode": "demo"
            if simulated
            else "mixed"
            if "mock" in {settings.payment_provider, settings.accounting_provider}
            else settings.network.name,
            "network": settings.network.name,
            "network_label": settings.network.label,
            "payment_provider": settings.payment_provider,
            "accounting_provider": settings.accounting_provider,
            "screening_provider": settings.screening_provider,
            "demo_available": simulated
            and settings.screening_provider == "fixture"
            and settings.decision_layer != "dual_process",
            "csv_import_available": csv_import_allowed,
            # How a reviewer clears a reviewable exception here: a signed-in approver, a shared
            # approval token, or not at all, in which case the console does not offer the form.
            "approval": "oidc" if settings.auth_mode == "oidc" else "token" if settings.approval_token else "off",
        }
        limits = getattr(workflow.payment_provider, "guard_limits", None)
        try:
            guard = limits() if limits else None
        except Exception:
            guard = None
        stop = store.payments_stop()
        body["guard"] = {
            "paused": stop is not None,
            "contract_paused": bool(guard and guard.get("paused")),
            "stopped_at": stop["stopped_at"] if stop else None,
            "stopped_by": person(stop["stopped_by"]) if stop else None,
            "start_agreed_by": [person(given) for given in stop["start_agreed_by"] if workflow.still_approver(given)]
            if stop
            else [],
            "approvals_needed": workflow.approvals_to_allow_payments(),
        }
        return body

    @app.post("/demo/start", tags=["console"], dependencies=[Depends(require_api_key)])
    def start_demo() -> dict[str, Any]:
        """Seed an empty, fully simulated deployment. Never reset records or submit a payment."""
        from .mock_adapters import MockAccountingConnector, MockPaymentProvider
        from .seed import seed_demo

        if not (
            settings.payment_provider == "mock"
            and settings.accounting_provider == "mock"
            and settings.screening_provider == "fixture"
            and settings.decision_layer != "dual_process"
            and isinstance(accounting, MockAccountingConnector)
            and isinstance(payment_provider, MockPaymentProvider)
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "demo_unavailable",
                    "message": "The example invoices only work with simulated payments, accounting and screening, and without a language model. Nothing was changed.",
                },
            )
        if store.list_invoices():
            return {"seeded": False, "reason": "Existing records were preserved."}
        if store.has_fixtures():
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "demo_records_exist",
                    "message": "This database already has example records. Start with a new one. Nothing was overwritten.",
                },
            )
        legitimate, suspicious = seed_demo(
            store,
            invoice_currency=settings.frappe_invoice_currency or "USD",
            settlement_to_invoice_rate=settings.settlement_to_invoice_rate,
        )
        return {"seeded": True, "invoice_ids": [legitimate, suspicious]}

    @app.post("/setup/checks", tags=["health"], dependencies=[Depends(require_api_key)])
    def setup_checks() -> dict[str, Any]:
        """Probe the ledger and the chain. Reads only: nothing is signed, sent or written."""
        return live_checks(workflow, settings)

    @app.get("/worker/status", tags=["health"], dependencies=[Depends(require_api_key)])
    def worker_status() -> dict[str, Any]:
        """What the background loop did lately, and what it asked a human to look at.

        The worker runs in its own process and records each pass. This reads those records back.
        The alerts are the ones the latest pass computed and stored, not recomputed here, so this
        endpoint and the pass history can never disagree about what was raised.
        """
        summary = store.worker_summary()
        detail = ((summary.get("last") or {}).get("detail")) or {}
        return {
            **summary,
            "alerts": detail.get("alerts", []),
            "alert_delivery": detail.get("alert_delivery", []),
        }

    def encode_cursor(position: int) -> str:
        return base64.urlsafe_b64encode(json.dumps([position]).encode()).decode().rstrip("=")

    def decode_cursor(raw: str) -> int:
        try:
            # A real cursor is a few dozen characters. Refusing longer input first keeps a crafted
            # one from reaching the JSON parser, where deep nesting raises RecursionError.
            if len(raw) > 64:
                raise ValueError(raw[:64])
            key = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
            # SQLite integers are signed 64-bit; a larger position cannot be one this API issued.
            if not (isinstance(key, list) and len(key) == 1 and type(key[0]) is int and 0 < key[0] < 2**63):
                raise ValueError(raw)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_cursor", "message": "The cursor is not one this API returned."},
            ) from None
        return key[0]

    @app.get("/invoices", tags=["invoices"], dependencies=[Depends(require_api_key)])
    def list_invoices(
        response: Response,
        limit: Annotated[int | None, Query(ge=1, le=500)] = None,
        cursor: str | None = None,
    ) -> list[dict[str, Any]]:
        """Invoices. Without limit or cursor, every invoice, newest change first, as before.

        With limit (1-500), one page, newest first by creation, so an invoice that changes while
        someone pages keeps its place: the
        X-Total-Count header counts all invoices, and while more remain, X-Next-Cursor and a Link
        header with rel="next" give the cursor for the next page. A cursor without a limit pages by 50.
        """
        if limit is None and cursor is None:
            return workflow.list_invoices()
        size = limit or 50
        items, next_key, total = workflow.invoice_page(size, decode_cursor(cursor) if cursor else None)
        response.headers["X-Total-Count"] = str(total)
        if next_key is not None:
            token = encode_cursor(next_key)
            response.headers["X-Next-Cursor"] = token
            response.headers["Link"] = f'</invoices?limit={size}&cursor={token}>; rel="next"'
        return items

    @app.post(
        "/invoices", status_code=status.HTTP_201_CREATED, tags=["invoices"], dependencies=[Depends(require_api_key)]
    )
    def create_invoice(
        request: Request,
        body: InvoiceCreateInput,
        idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    ) -> dict[str, Any]:
        key = validate_idempotency_key(idempotency_key)
        invoice = _domain_invoice(body)
        created, is_new = workflow.create_invoice(invoice, key, uploaded_by=signed_in(request))
        response = workflow.get_invoice(created.id)
        response["created"] = is_new
        return response

    @app.post(
        "/invoices/import",
        status_code=status.HTTP_201_CREATED,
        tags=["invoices"],
        dependencies=[Depends(require_api_key)],
    )
    def import_invoice(
        request: Request,
        body: InvoiceImportInput,
        idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    ) -> dict[str, Any]:
        key = validate_idempotency_key(idempotency_key)
        invoice, is_new = workflow.import_invoice(body.external_invoice_id, key)
        actor = signed_in(request)
        if actor:
            # The path names no invoice, so require_api_key() could not record who asked.
            store.record_identity_action(invoice.id, "import_invoice", actor)
        response = workflow.get_invoice(invoice.id)
        response["created"] = is_new
        return response

    @app.post("/invoices/csv", tags=["invoices"], dependencies=[Depends(require_api_key)])
    def import_csv(request: Request, body: CSVImportInput) -> dict[str, Any]:
        """Check a CSV list of invoices, and with the `plan_id` of that check import it into the simulated accounting system.

        Without `plan_id` nothing is written. One problem anywhere in the file and nothing is imported.
        Refused unless accounting, payments and screening are simulated and no external planner is used.
        """
        from .csv_import import CSVFormatError, plan_import, run_import

        if not csv_import_allowed:
            raise WorkflowError(
                409,
                "csv_import_unavailable",
                "CSV import needs simulated accounting, payments and screening, no external planner, and a deployment of your own.",
            )
        try:
            # Two files at once could each be checked against records the other is about to change.
            with csv_import_lock:
                plan = plan_import(
                    store,
                    accounting,
                    body.content,
                    duplicate_window_days=settings.risk_duplicate_window_days,
                    own_addresses=workflow.own_addresses(),
                )
                checked = plan.as_dict()
                if body.plan_id is None:
                    return checked
                if checked["ready"] and body.plan_id != checked["plan_id"]:
                    raise WorkflowError(
                        409,
                        "csv_check_outdated",
                        "The records changed since this file was checked, so nothing was imported. Check it again.",
                    )
                return run_import(workflow, accounting, plan, request.state.identity.record() if oidc else None)
        except CSVFormatError as exc:
            raise WorkflowError(422, "csv_unreadable", str(exc)) from exc

    @app.post(
        "/invoices/upload",
        status_code=status.HTTP_201_CREATED,
        tags=["invoices"],
        dependencies=[Depends(require_api_key)],
    )
    def upload_invoice(
        request: Request,
        body: InvoiceUploadInput,
        idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    ) -> dict[str, Any]:
        """Ingest raw invoice document with cryptographic isolation against prompt injection."""
        key = validate_idempotency_key(idempotency_key)
        raw_bytes = body.document_content.encode("utf-8")
        doc_hash = hashlib.sha256(raw_bytes).hexdigest()

        lines = body.lines
        if not lines:
            lines = [InvoiceLineInput(item_code="STANDARD-LINE-ITEM", quantity=Decimal("1"), amount=body.amount)]

        create_body = InvoiceCreateInput(
            supplier_id=body.supplier_id,
            invoice_number=body.invoice_number,
            invoice_date=body.invoice_date,
            due_date=body.due_date,
            amount=body.amount,
            currency=body.currency,
            invoice_payee_address=body.invoice_payee_address,
            lines=lines,
            purchase_invoice_id=body.purchase_invoice_id,
            purchase_order_ids=body.purchase_order_ids,
            receipt_ids=body.receipt_ids,
            payment_terms=body.payment_terms,
            source_document_hash=doc_hash,
            untrusted_text=body.document_content,
        )
        invoice = _domain_invoice(create_body)
        created, is_new = workflow.create_invoice(invoice, key, uploaded_by=signed_in(request))
        response = workflow.get_invoice(created.id)
        response["created"] = is_new
        response["document_hash"] = doc_hash
        response["prompt_defense"] = {
            "quarantined": True,
            "source_text_hash": invoice.source_text_hash,
            "isolation": "Untrusted text hashed and isolated from payment authorization",
        }
        return response

    @app.get("/invoices/{invoice_id}", tags=["invoices"], dependencies=[Depends(require_api_key)])
    def get_invoice(invoice_id: str) -> dict[str, Any]:
        return workflow.get_invoice(invoice_id)

    @app.post("/invoices/{invoice_id}/evaluate", tags=["workflow"], dependencies=[Depends(require_api_key)])
    def evaluate(invoice_id: str) -> dict[str, Any]:
        return workflow.evaluate(invoice_id)

    @app.post(
        "/invoices/{invoice_id}/link",
        tags=["workflow"],
        dependencies=[Depends(require_api_key), Depends(require_human_approval_token)],
    )
    def link_invoice(request: Request, invoice_id: str, body: InvoiceLinkInput) -> dict[str, Any]:
        """Match a captured invoice to an ERPNext payable record.

        This is the only way a captured invoice becomes payable, and it adopts the accounting
        record's amount, currency and lines. Approving the captured document itself never does.
        """
        return workflow.link_to_purchase_invoice(invoice_id, body.purchase_invoice_id, reviewer(request, body.reviewer))

    @app.post(
        "/invoices/{invoice_id}/approval",
        tags=["workflow"],
        dependencies=[Depends(require_api_key), Depends(require_human_approval_token)],
    )
    def approve(request: Request, invoice_id: str, body: ApprovalInput) -> dict[str, Any]:
        record = body.model_dump()
        record["reviewer"] = reviewer(request, body.reviewer)
        if oidc is not None:
            record["reviewer_identity"] = request.state.identity.record()
        return workflow.approve(invoice_id, record)

    @app.post(
        "/invoices/{invoice_id}/reopen",
        tags=["workflow"],
        dependencies=[Depends(require_api_key), Depends(require_human_approval_token)],
    )
    def reopen(request: Request, invoice_id: str, body: ReopenInput) -> dict[str, Any]:
        """Take a reviewer's rejection back and evaluate the invoice again. It approves nothing."""
        record: dict[str, Any] = {"reviewer": reviewer(request, body.reviewer), "note": body.note}
        if oidc is not None:
            record["reviewer_identity"] = request.state.identity.record()
        return workflow.reopen(invoice_id, record)

    @app.post("/invoices/{invoice_id}/payment", tags=["payments"], dependencies=[Depends(require_api_key)])
    def submit_payment(request: Request, invoice_id: str, body: PaymentInput | None = None) -> dict[str, Any]:
        return workflow.submit_payment(
            invoice_id,
            review_hash=body.review_hash if body else None,
            evidence_hash=body.evidence_hash if body else None,
            authorization_identity=request.state.identity.record() if oidc else None,
            authorization_session_hash=request.state.session_hash if oidc else None,
            authorized_by=None if oidc else {"kind": settings.auth_mode},
        )

    @app.post("/invoices/{invoice_id}/payment/reconcile", tags=["payments"], dependencies=[Depends(require_api_key)])
    def reconcile_payment(invoice_id: str) -> dict[str, Any]:
        """Ask the provider and the chain what became of the existing payment. Never issues a new permit."""
        return workflow.reconcile_payment(invoice_id)

    @app.post(
        "/invoices/{invoice_id}/payment/erp-writeback", tags=["accounting"], dependencies=[Depends(require_api_key)]
    )
    def retry_erp_writeback(invoice_id: str) -> dict[str, Any]:
        return workflow.retry_erp_writeback(invoice_id)

    @app.post(
        "/invoices/{invoice_id}/payment/booked-by-hand", tags=["accounting"], dependencies=[Depends(require_api_key)]
    )
    def booked_by_hand(invoice_id: str, body: BookedByHandInput) -> dict[str, Any]:
        """Say that you booked a payment by hand, for a payment the app must not book on the invoice's bill.

        The app does not look the entry up. It books the network fee, if there is one.
        """
        return workflow.booked_by_hand(invoice_id, body.entry_id.strip())

    @app.get("/invoices/{invoice_id}/case", tags=["invoices"], dependencies=[Depends(require_api_key)])
    def invoice_case(invoice_id: str):
        """The case file for a held invoice, or 404 when it has none.

        Read-only. A cleared case means the latest evaluation failed no check, which is not an
        approval: the invoice still needs its own decision and its own authorization to be paid.
        """
        case = workflow.get_case(invoice_id)
        if case is None:
            return JSONResponse(status_code=404, content={"code": "no_case"})
        return case

    @app.get("/invoices/{invoice_id}/events", tags=["audit"], dependencies=[Depends(require_api_key)])
    def events(invoice_id: str) -> list[dict[str, Any]]:
        return workflow.events(invoice_id)

    @app.get("/suppliers", tags=["risk"], dependencies=[Depends(require_api_key)])
    def suppliers() -> list[dict[str, Any]]:
        """Counterparties with their latest screening, risk tier and resulting automatic limit."""
        return supplier_risk_overview(workflow)

    @app.post("/monitoring/rescreen", tags=["risk"], dependencies=[Depends(require_api_key)])
    def rescreen(force: bool = False, source: str = "api") -> list[dict[str, Any]]:
        """Re-screen counterparties with open invoices, recording each result.

        A change in risk profile is written to the audit chain of every open invoice it affects.
        Screening authorizes nothing: the result flows into the same evidence and policy.
        """
        return [item.to_dict() for item in rescreen_suppliers(workflow, force=force, source=source)]

    @app.get("/forecast", tags=["planning"], dependencies=[Depends(require_api_key)])
    def treasury_forecast(days: int = 30) -> dict[str, Any]:
        """Forward coverage: what is due, and the first date the balance stops covering it.

        Read-only. Obligations are walked in due-date order, keeping the treasury reserve
        intact, and obligations the agent may not pay are still counted as money owed.
        The guard's current budgets ride along so the treasury screen can show the hard caps
        beside the coverage they constrain.
        """
        body = build_forecast(workflow, days=max(1, min(days, 365))).to_dict()
        limits = getattr(workflow.payment_provider, "guard_limits", None)
        try:
            guard = limits() if limits else None
        except Exception:
            guard = None
        if guard:
            epoch_spent = 0
            reader = getattr(workflow.payment_provider, "guard_epoch_spent", None)
            try:
                epoch_spent = int(reader() or 0) if reader else 0
            except Exception:
                epoch_spent = 0
            body["guard_caps_usdc"] = {
                "per_payment": guard.get("per_payment_cap", 0) / 10**6,
                "epoch": guard.get("epoch_cap", 0) / 10**6,
                "recipient_epoch": guard.get("recipient_epoch_cap", 0) / 10**6,
                "epoch_days": round(guard.get("epoch_length", 0) / 86400, 2),
                "epoch_seconds": guard.get("epoch_length", 0),
                "epoch_spent": epoch_spent / 10**6,
                "paused": bool(guard.get("paused", 0)) or store.payments_stop() is not None,
            }
        return body

    @app.get("/plan", tags=["planning"], dependencies=[Depends(require_api_key)])
    def payment_plan() -> dict[str, Any]:
        """Which payable to pay first, given the treasury balance and the reserve floor.

        Read-only advice: it evaluates each invoice without recording a decision, and every
        invoice it ranks must still pass its own policy checks and settle through the same
        guarded payment path.
        """
        prioritiser = PaymentPrioritiser(workflow, planner=build_order_planner(settings))
        body = prioritiser.plan().to_dict()
        # The plan previews every invoice, including ones nobody has evaluated. Their ids come with
        # it, in one query, so a reader can mark those rows as previews. Not part of the plan digest.
        body["unevaluated"] = workflow.store.unevaluated_invoice_ids()
        return body

    @app.get("/plans", tags=["planning"], dependencies=[Depends(require_api_key)])
    def recorded_payment_plans() -> dict[str, Any]:
        """Recent durable worker advice and execution outcomes. Reading never executes a plan."""
        plans = workflow.store.payment_plan_history()
        return {"plans": plans, "count": len(plans)}

    @app.get("/payments", tags=["audit"], dependencies=[Depends(require_api_key)])
    def list_payments_endpoint(confirmation: str | None = None, ledger: str | None = None) -> dict[str, Any]:
        """Every payment the agent authorized, with what became of each one. Open ones come first, then the failed
        ones nobody has paid again, then the rest, newest first. `count` says how many there are, `shown` how many
        of them are in `payments`.

        The settlement log. A payment that failed is in here too, with the reason, because a log
        that only records successes cannot answer the question an operator actually has.
        """
        return list_payments(workflow, confirmation=confirmation, ledger=ledger, open_first=True)

    @app.get("/payments/export", tags=["audit"], dependencies=[Depends(require_api_key)])
    def export_payments(confirmation: str | None = None, ledger: str | None = None) -> Response:
        """The settlement log as a CSV an accountant can open.

        Every payment GET /payments counts, also the ones it leaves out of a long list, one per line. Amounts are plain decimals, the recipient
        and transaction hash are included for reconciliation against the chain, and the outcome
        column says in one word whether this payment succeeded. Read-only; it never invents a row.
        A text a spreadsheet would run as a formula gets a leading apostrophe.
        """
        import csv
        import io

        def text(value: str | None) -> str:
            # Suppliers choose their invoice numbers. A plain number such as -123 is no formula.
            value = value or ""
            formula = value.startswith(("=", "+", "-", "@", "\t", "\r", "\n"))
            return f"'{value}" if formula and not re.fullmatch(r"[+-][0-9]+([.,][0-9]+)?", value) else value

        log = list_payments(workflow, confirmation=confirmation, ledger=ledger, limit=None)
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "invoice_number",
                "supplier_id",
                "purchase_invoice_id",
                "amount_usdc",
                "recipient",
                "outcome",
                "confirmation_status",
                "ledger_status",
                "fee_usdc",
                "transaction_hash",
                "payment_entry",
                "fee_entry",
                "attempt",
            ]
        )
        for row in log["payments"]:
            invoice = workflow.store.get_invoice(row["invoice_id"])
            writer.writerow(
                [
                    text(row["invoice_number"]),
                    text(row["supplier_id"]),
                    text(invoice.purchase_invoice_id if invoice else ""),
                    row["amount_usdc"],
                    row["recipient"] or "",
                    row["outcome"]["code"],
                    row["confirmation_status"],
                    row["erp_status"] or "",
                    row["fee_usdc"] or "",
                    row["transaction_hash"] or "",
                    text(row["erp_entry_id"]),
                    text(row["erp_fee_entry_id"]),
                    # A replaced attempt repeats the invoice's amount; summing only live rows counts it once.
                    "replaced" if row.get("replaced") else "live",
                ]
            )
        return Response(
            buffer.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="arc-payables-settlements.csv"'},
        )

    @app.get("/payments/", include_in_schema=False)
    def payments_with_a_slash(request: Request) -> RedirectResponse:
        # The route below would take this as a payment without a name.
        return RedirectResponse(request.url.replace(path="/payments"))

    def payment_not_found(exc: LookupError) -> HTTPException:
        if isinstance(exc, AmbiguousReference):
            detail = {"code": "payment_reference_ambiguous", "message": str(exc), "matches": exc.matches}
            return HTTPException(status_code=409, detail=detail)
        return HTTPException(status_code=404, detail={"code": "payment_not_found", "message": str(exc)})

    @app.get("/payments/{reference:path}", tags=["audit"], dependencies=[Depends(require_api_key)])
    def payment_report_endpoint(reference: str) -> dict[str, Any]:
        """One payment's whole story: decision, authorization, submission, settlement, ledger.

        Reachable by invoice id, invoice number, payment id or transaction hash, because the thing
        an operator usually holds is a hash from a block explorer. A number several suppliers use is
        refused with 409 and the invoices it could mean. The raw permit signature is not
        returned; whether it verifies against the configured signer is.
        """
        try:
            return payment_report(workflow, reference)
        except LookupError as exc:
            raise payment_not_found(exc) from exc

    @app.post("/payments/{reference:path}/verify", tags=["audit"], dependencies=[Depends(require_api_key)])
    def verify_payment_endpoint(reference: str) -> dict[str, Any]:
        """Ask the provider and the chain again about one settlement. Reads only; sends nothing."""
        try:
            return verify_payment(workflow, reference)
        except LookupError as exc:
            raise payment_not_found(exc) from exc

    @app.get("/audit/verify", tags=["audit"], dependencies=[Depends(require_api_key)])
    def verify_audit() -> dict[str, Any]:
        """Recompute the audit chain, so a reviewer can tell the record was not rewritten."""
        return store.verify_audit_chain()

    @app.post("/reconciliation/run", tags=["audit"], dependencies=[Depends(require_api_key)])
    def run_reconciliation() -> dict[str, Any]:
        """Compare every recorded payment with what the guard settled on chain. Reads only.

        An unreadable chain is refused rather than reported as clean: no comparison happened, and
        that is a different answer from "nothing is wrong".
        """
        from .reconcile import ReconciliationUnavailable, reconcile

        try:
            return reconcile(store, settings).to_dict()
        except ReconciliationUnavailable as exc:
            raise HTTPException(status_code=503, detail={"code": "chain_unreadable", "message": str(exc)}) from exc

    @app.get("/reconciliation/status", tags=["audit"], dependencies=[Depends(require_api_key)])
    def reconciliation_status() -> dict[str, Any]:
        """How far the payments on the blockchain were compared. Reads the database, not the blockchain."""
        from .reconcile import unknown_payments
        from .verify_arc import provider_view

        guard = provider_view(settings).guard_address
        history = store.contract_history(settings.network.chain_id, guard) if guard else None
        return {
            "compared_through": history["through_time"] if history else None,
            "caught_up": bool(history and history["caught_up"]),
            "unknown_payments": len(unknown_payments(store, settings)),
        }

    @app.post("/webhooks/circle", tags=["webhooks"])
    async def circle_webhook(request: Request) -> JSONResponse:
        """Verify a Circle notification and record it. Nothing here confirms or creates a payment.

        The signature over the raw bytes is the only credential Circle can present, so the route
        takes no API key. A verified notification is claimed once by id, and a duplicate is a no-op
        success. Handling ends there: no payment is read into a new state, and the existing
        chain-checked worker reconcile remains the only thing that may move one forward.
        """
        if settings.payment_provider != "circle" or webhook_keys is None:
            return _webhook_error(
                503, "webhook_not_configured", "Circle notifications are not enabled on this deployment."
            )
        content_type = request.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        if content_type != "application/json":
            return _webhook_error(415, "invalid_content_type", "The notification must use application/json.")
        body_limit = min(65_536, max(0, int(settings.circle_webhook_max_body_bytes)))
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > body_limit:
                return _webhook_error(413, "body_too_large", "The notification is too large.")
            chunks.append(chunk)
        body = b"".join(chunks)
        key_id = request.headers.get("X-Circle-Key-Id")
        signature = request.headers.get("X-Circle-Signature")
        if not key_id or not signature:
            return _webhook_error(400, "missing_headers", "The signature and key id headers are required.")
        if len(key_id) > 256:
            return _webhook_error(401, "invalid_signature", "The notification signature did not verify.")
        async with webhook_lookup_lock:
            now = time.monotonic()
            if now - webhook_lookup_state["window_start"] >= 60:
                webhook_lookup_state["window_start"] = now
                webhook_lookup_state["ids"].clear()
            lookup_ids = webhook_lookup_state["ids"]
            blocked_lookup = key_id not in lookup_ids and len(lookup_ids) >= 4
            if not blocked_lookup:
                lookup_ids.add(key_id)
        if blocked_lookup:
            return _webhook_error(401, "invalid_signature", "The notification signature did not verify.")
        try:
            public_key = webhook_keys(key_id)
        except CircleNotificationKeyUnavailable:
            webhook_log.warning("circle webhook key_unavailable")
            return _webhook_error(
                503, "key_unavailable", "The signing key could not be fetched. Nothing was scheduled."
            )
        if public_key is None or not verify_notification_signature(body, signature, public_key):
            webhook_log.warning("circle webhook invalid_signature")
            return _webhook_error(401, "invalid_signature", "The notification signature did not verify.")
        try:
            payload = json.loads(body)
        except ValueError:
            return _webhook_error(400, "invalid_notification", "The notification is missing required fields.")
        fields = _circle_notification_fields(payload)
        if fields is None:
            return _webhook_error(400, "invalid_notification", "The notification is missing required fields.")
        event_type, notification_id, transaction_id = fields
        if notification_id is None:
            # No stable id in the payload. The key id and the exact received bytes are the only
            # things that distinguish one delivery, so they become the replay key.
            notification_id = hashlib.sha256(key_id.encode() + body).hexdigest()
        invoice_id = None
        outcome = "ignored"
        if event_type in CIRCLE_WEBHOOK_EVENTS:
            if not transaction_id:
                return _webhook_error(400, "invalid_notification", "The notification is missing required fields.")
            match = store.find_payment_by_operation(transaction_id)
            if match is not None and match[1].get("state") in CIRCLE_WEBHOOK_PENDING_STATES:
                invoice_id = match[0]
                outcome = "recorded"
            else:
                outcome = "unmatched"
        try:
            claimed = store.claim_circle_notification(
                notification_id,
                key_id,
                event_type,
                outcome,
                provider_transaction_id=transaction_id,
                invoice_id=invoice_id,
            )
        except Exception:
            webhook_log.error("circle webhook store_unavailable")
            return _webhook_error(
                503, "store_unavailable", "The notification could not be recorded. Nothing was scheduled."
            )
        if not claimed:
            return JSONResponse(status_code=200, content={"status": "duplicate"})
        webhook_log.info("circle webhook %s %s", notification_id, outcome)
        return JSONResponse(status_code=200, content={"status": outcome})

    def tell_someone(code: str, summary: str, detail: dict[str, Any]) -> None:
        """Send one alert now. The worker repeats it, but only while payments are stopped, and only if it runs."""
        from .alerting import WARNING, Alert, WebhookSink, log_alerts

        alert = Alert(code, WARNING, summary, detail)
        log_alerts([alert])
        if settings.alert_webhook_url and WebhookSink(
            settings.alert_webhook_url, min_interval_seconds=0, timeout=10.0
        ).send([alert]):
            print(f"alert {code} could not be delivered", file=sys.stderr, flush=True)

    @app.post("/guard/pause", tags=["operations"], dependencies=[Depends(require_api_key)])
    def pause_guard(request: Request, background: BackgroundTasks) -> dict[str, Any]:
        """Stop all payments, with every payment provider. Payments that already started can still go through."""
        actor: dict[str, Any] = {"reviewer": "shared key"}
        if oidc is not None:
            actor = {"reviewer": request.state.identity.id, "reviewer_identity": request.state.identity.record()}
        started = workflow.stop_payments(actor)
        background.add_task(tell_someone, "payments_stopped", "all payments were stopped", {"already_started": started})
        return {"ok": True, "paused": True, "already_started": started}

    @app.post("/guard/unpause", tags=["operations"], dependencies=[Depends(require_api_key)])
    def unpause_guard(
        request: Request,
        background: BackgroundTasks,
        body: AllowPaymentsInput | None = None,
        x_approval_token: Annotated[str | None, Header(alias="X-Approval-Token")] = None,
    ) -> dict[str, Any]:
        """Allow payments again. It takes an approver, or two different ones with the second approver rule on."""
        named = body.reviewer if body else None
        if oidc is not None or settings.approval_token:
            require_human_approval_token(request, x_approval_token)
            named = reviewer(request, named)
        elif workflow.approvals_to_allow_payments() > 1:
            named = reviewer(request, named)
        actor: dict[str, Any] = {"reviewer": named or "shared key"}
        if oidc is not None:
            actor["reviewer_identity"] = request.state.identity.record()
        if workflow.allow_payments(actor) is not None:
            return {"ok": True, "paused": True, "waiting_for_second_person": True}
        background.add_task(tell_someone, "payments_allowed", "payments are allowed again", {})
        return {"ok": True, "paused": False}

    @app.get("/backups", tags=["operations"], dependencies=[Depends(require_api_key)])
    def list_backup_files() -> dict[str, Any]:
        """Backups held on this host, newest first. A file without a manifest is shown as incomplete."""
        from .backup import backup_status, list_backups

        rows = list_backups(settings.backup_directory)
        return {"backups": rows, "count": len(rows), "status": backup_status(settings, store.in_use_since())}

    @app.post(
        "/backups", status_code=status.HTTP_201_CREATED, tags=["operations"], dependencies=[Depends(require_api_key)]
    )
    def create_backup_now() -> dict[str, Any]:
        """Back up the live database locally, verify the copy, then publish it with its manifest.

        Local only. An off-host copy is the CLI's --hook, which is deliberately not reachable from
        here: nothing leaves the host because a button was pressed.
        """
        from .backup import BackupError, create_backup, data_reaches

        try:
            result = create_backup(
                settings.database_path,
                settings.backup_directory,
                keep=settings.backup_keep,
                keep_days=settings.backup_keep_days,
            )
        except BackupError as exc:
            raise HTTPException(status_code=409, detail={"code": "backup_failed", "message": str(exc)}) from exc
        manifest = result.manifest
        return {
            "name": result.path.name,
            "size_bytes": manifest.get("size_bytes"),
            "sha256": manifest.get("sha256"),
            "data_reaches": data_reaches((manifest.get("database") or {}).get("recovery_point")),
            "pruned": manifest.get("pruned", []),
        }

    @app.post("/backups/restore-drill", tags=["operations"], dependencies=[Depends(require_api_key)])
    def run_restore_drill(body: RestoreDrillInput) -> dict[str, Any]:
        """Restore one held backup into a disposable file and prove the copy is usable.

        The backup is chosen from the listing, never by a path, and the drill cannot target the live
        database. Nothing in the live store changes.
        """
        from .backup import BackupError, list_backups, restore_drill
        from .domain import utcnow

        names = {row["name"] for row in list_backups(settings.backup_directory)}
        if body.backup not in names:
            raise HTTPException(
                status_code=404, detail={"code": "backup_not_found", "message": "No held backup has that name."}
            )
        scratch = settings.backup_directory / "drills" / f"restore-{utcnow():%Y%m%dT%H%M%S%fZ}.sqlite3"
        try:
            drill = restore_drill(
                settings.backup_directory / body.backup, scratch, live_database=settings.database_path
            )
        except BackupError as exc:
            raise HTTPException(status_code=409, detail={"code": "restore_drill_failed", "message": str(exc)}) from exc
        # The drill's own report names filesystem paths. The console needs the verdict, not the host layout.
        return {
            "ok": drill["ok"],
            "name": body.backup,
            "restore_seconds": drill["restore_seconds"],
            "checked_at": drill["checked_at"],
            "manifest_created_at": drill.get("manifest_created_at"),
            "checkpoint": drill.get("checkpoint"),
            "counts": (drill.get("database") or {}).get("counts"),
        }

    @app.get("/receivables", tags=["planning"], dependencies=[Depends(require_api_key)])
    def list_open_receivables_endpoint() -> dict[str, Any]:
        """Expected inflows not yet collected, in expected-date order. They inform the forecast only."""
        rows = store.list_open_receivables()
        return {
            "receivables": [{**row, "amount_usdc": row["amount_units"] / 10**6} for row in rows],
            "count": len(rows),
        }

    @app.post("/receivables/sync", tags=["planning"], dependencies=[Depends(require_api_key)])
    def sync_receivables() -> dict[str, Any]:
        """Read open Sales Invoices from the accounting system and record them as expected inflows.

        Re-running this replaces a row by its external id, so it never double counts, and drops open rows
        that are no longer reported. Nothing here authorizes or moves anything.
        """
        try:
            receivables = accounting.list_receivables()
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail={
                    "code": "accounting_unreadable",
                    "message": "The accounting system could not be read. Nothing was saved.",
                },
            ) from exc
        for receivable in receivables:
            store.record_receivable(
                {
                    "external_id": receivable.external_id,
                    "customer": receivable.customer,
                    "reference": receivable.reference,
                    "amount_units": receivable.amount_units,
                    "currency": receivable.currency,
                    "expected_date": receivable.expected_date.isoformat(),
                    "source": receivable.source,
                }
            )
        if getattr(accounting, "configured", True):
            store.drop_open_receivables_except([receivable.external_id for receivable in receivables])
        return {"recorded": len(receivables)}

    @app.post("/receivables/{external_id}/collect", tags=["planning"], dependencies=[Depends(require_api_key)])
    def collect_receivable(external_id: str) -> dict[str, Any]:
        """Stop counting an expected inflow once its money has arrived."""
        if not store.mark_receivable_collected(external_id):
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "receivable_not_found",
                    "message": "There is no open sales invoice with this id. Nothing was changed.",
                },
            )
        return {"collected": external_id}

    @app.post("/alerts/test", tags=["operations"], dependencies=[Depends(require_api_key)])
    def send_test_alert() -> dict[str, Any]:
        """Send one clearly labelled test alert through the sink the worker uses.

        The destination is reported as its host only: a webhook URL can carry a credential in its path.
        """
        from urllib.parse import urlsplit

        from .alerting import WARNING, Alert, WebhookSink

        url = settings.alert_webhook_url
        if not url:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "alert_destination_missing",
                    "message": "ALERT_WEBHOOK_URL is not set. Alerts are saved on each run, but nobody gets a message.",
                },
            )
        host = urlsplit(url).hostname or "configured destination"
        alert = Alert(
            code="delivery_test",
            severity=WARNING,
            summary="Test alert: alerts arrive here",
            detail={
                "source": "operator console",
                "note": "Someone pressed the test button in the console.",
            },
        )
        failures = WebhookSink(url, min_interval_seconds=0, timeout=10.0).send([alert])
        if failures:
            return {"delivered": False, "destination": host, "error": failures[0].get("error", "unknown error")}
        return {"delivered": True, "destination": host}

    return app


def _domain_invoice(body: InvoiceCreateInput) -> InvoiceRecord:
    lines = tuple(
        InvoiceLine(
            item_code=line.item_code,
            quantity=str(line.quantity),
            amount_units=usdc_to_units(line.amount),
            purchase_order_line_id=line.purchase_order_line_id,
            receipt_line_ids=tuple(line.receipt_line_ids),
        )
        for line in body.lines
    )
    text_hash = hashlib.sha256(body.untrusted_text.encode("utf-8")).hexdigest() if body.untrusted_text else None
    source_hash = body.source_document_hash
    if source_hash:
        source_hash = source_hash.removeprefix("0x").lower()
    else:
        material = {
            "supplier_id": body.supplier_id,
            "invoice_number": body.invoice_number,
            "invoice_date": body.invoice_date.isoformat(),
            "due_date": body.due_date.isoformat(),
            "amount": str(body.amount),
            "currency": body.currency,
            "invoice_payee_address": body.invoice_payee_address,
            "lines": [line.model_dump(mode="json") for line in body.lines],
        }
        source_hash = hashlib.sha256(repr(sorted(material.items())).encode()).hexdigest()
    return InvoiceRecord(
        id=str(uuid.uuid4()),
        supplier_id=body.supplier_id,
        invoice_number=body.invoice_number,
        invoice_date=body.invoice_date,
        due_date=body.due_date,
        amount_units=usdc_to_units(body.amount),
        currency=body.currency,
        invoice_payee_address=body.invoice_payee_address,
        lines=lines,
        purchase_invoice_id=body.purchase_invoice_id,
        purchase_order_ids=tuple(body.purchase_order_ids),
        receipt_ids=tuple(body.receipt_ids),
        discount_percent=str(body.discount_percent) if body.discount_percent is not None else None,
        discount_deadline=body.discount_deadline,
        payment_terms=body.payment_terms,
        source_text_hash=text_hash,
        source_document_hash=source_hash,
    )


app = create_app()
