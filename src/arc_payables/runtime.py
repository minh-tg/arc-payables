"""Build the shared application workflow without constructing the HTTP app.

The API and worker must use the same adapters and policy, but a worker process has no reason to
import FastAPI, mount static files, or create a second application object. This module is the
composition root shared by both entry points.
"""

from __future__ import annotations

from typing import Any

from .circle_adapter import CircleDeveloperControlledWalletProvider
from .currency import USDCOnlyConverter
from .domain import ScreeningStatus
from .local_payment import LocalKeyPaymentProvider
from .mock_adapters import MockPaymentProvider
from .policy import DeterministicPolicy
from .ports import CurrencyConverter
from .screening import build_screening_provider
from .security import EIP712PermitSigner, SignerBackendUnavailable, build_permit_signer
from .service import APWorkflow
from .settings import Settings
from .store import SQLiteEvidenceStore


class DisabledPaymentProvider:
    """A fail-closed adapter used when a real payment provider is incomplete."""

    wallet_address = None
    guard_address = None

    def get_balance(self):
        raise RuntimeError("Circle payment configuration is incomplete")

    def screen_address(self, address):
        return ScreeningStatus.UNAVAILABLE

    def inspect_payment(self, payment):
        raise RuntimeError("Circle payment configuration is incomplete")

    def submit_authorized(self, payment, on_transaction=None):
        raise RuntimeError("Circle payment configuration is incomplete")


class MissingPermitSigner:
    """Stands in while no policy signing key is configured. It signs nothing."""

    address = ""

    def sign(self, permit) -> str:
        raise SignerBackendUnavailable("No policy signing key is configured.")

    def verify(self, permit, signature: str) -> bool:
        return False

    def sign_digest(self, digest: bytes) -> str:
        raise SignerBackendUnavailable("No policy signing key is configured.")


#: Public, test-only key: default mock API and worker processes must share an audit key across restarts.
#: Anyone can sign with it, so a deployment set up for real payments never uses it.
MOCK_SIGNING_KEY = "0x" + "01".zfill(64)


def audit_address(settings: Settings) -> str | None:
    """The address whose signatures the history carries, as far as the settings say without reading a key."""
    if settings.payment_provider == "mock":
        return EIP712PermitSigner(MOCK_SIGNING_KEY).address
    return (settings.permit_signing_address or "").strip() or None


def retired_audit_addresses(settings: Settings) -> tuple[str, ...]:
    """Addresses that signed older entries and still count."""
    retired = tuple(getattr(settings, "permit_signing_retired_addresses", ()) or ())
    if settings.payment_provider == "mock" and not retired:
        return ("0x1adA8458F97B5C14Ed9bd348befaf5028F444249", "0x05126eA45959249eA33ef8998EB71698c01ABd2b")
    return retired


def build_workflow(
    settings: Settings,
    *,
    store: SQLiteEvidenceStore | None = None,
    accounting: Any | None = None,
    payment_provider: Any | None = None,
    signer: Any | None = None,
    converter: CurrencyConverter | None = None,
) -> APWorkflow:
    """Construct the durable workflow and its providers for either process entry point."""
    if settings.network.name == "mainnet":
        import logging

        logging.getLogger("arc_payables").warning(
            "Running on Arc mainnet: payments move real USDC, and the PaymentGuard contract has not been audited."
        )
    store = store or SQLiteEvidenceStore(settings.database_path)
    store.initialize()
    store.bind_network(settings.network.name, settings.network.chain_id, settings.network.label)

    if accounting is None:
        from . import connectors

        accounting = connectors.create(settings.accounting_provider, settings, store)
        if settings.network.name == "mainnet":
            connectors.require_mainnet_ready(accounting, settings.accounting_provider)
    if payment_provider is None:
        if settings.payment_provider == "circle":
            if settings.circle_ready:
                signer = signer or build_permit_signer(settings)
                payment_provider = CircleDeveloperControlledWalletProvider(settings, signer)
            else:
                payment_provider = DisabledPaymentProvider()
        elif settings.payment_provider == "local":
            if settings.local_payment_ready:
                signer = signer or build_permit_signer(settings)
                payment_provider = LocalKeyPaymentProvider(settings, signer)
            else:
                payment_provider = DisabledPaymentProvider()
        else:
            payment_provider = MockPaymentProvider(store, signer=signer or EIP712PermitSigner(MOCK_SIGNING_KEY))
    if signer is None:
        signer = getattr(payment_provider, "signer", None)
    if signer is None and settings.payment_provider == "mock":
        signer = EIP712PermitSigner(MOCK_SIGNING_KEY)
    elif signer is None and settings.policy_signing_configured:
        # Other payment settings are missing, so nothing can be paid yet. The history is signed all the same.
        signer = build_permit_signer(settings)

    retired = retired_audit_addresses(settings)
    if signer is None and (retired or store.has_signed_entries()):
        # Unsigned entries after signed ones break the audit check and every later backup for good.
        raise SignerBackendUnavailable(
            "The audit history is signed, but no signing key is configured. Set PERMIT_SIGNING_PRIVATE_KEY or the "
            "PKCS#11 settings, or start with a new DATABASE_PATH and without PERMIT_SIGNING_RETIRED_ADDRESSES."
        )
    # Without a key the entries stay unsigned, and the audit check reports that instead of vouching for them.
    store.set_audit_signer(signer, retired_addresses=retired)
    if converter is None:
        converter = USDCOnlyConverter(
            invoice_currency=settings.frappe_invoice_currency or "USD",
            settlement_to_invoice_rate=settings.settlement_to_invoice_rate,
        )
    policy = DeterministicPolicy(settings, converter)
    return APWorkflow(
        store,
        accounting,
        payment_provider,
        signer or MissingPermitSigner(),
        policy,
        settings,
        screener=build_screening_provider(settings, store),
    )
