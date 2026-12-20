"""Build the shared application workflow without constructing the HTTP app.

The API and worker must use the same adapters and policy, but a worker process has no reason to
import FastAPI, mount static files, or create a second application object. This module is the
composition root shared by both entry points.
"""

from __future__ import annotations

from typing import Any

from .circle_adapter import CircleDeveloperControlledWalletProvider
from .currency import MultiCurrencyConverter, USDCOnlyConverter
from .ports import CurrencyConverter
from .domain import ScreeningStatus
from .frappe_adapter import FrappeAccountingConnector
from .local_payment import LocalKeyPaymentProvider
from .mock_adapters import MockAccountingConnector, MockPaymentProvider
from .policy import DeterministicPolicy
from .screening import build_screening_provider
from .security import EIP712PermitSigner, build_permit_signer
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
        accounting = (
            FrappeAccountingConnector(settings)
            if settings.accounting_provider == "frappe"
            else MockAccountingConnector(
                store,
                invoice_currency=settings.frappe_invoice_currency or "USD",
                settlement_currency=settings.settlement_currency,
                settlement_to_invoice_rate=settings.settlement_to_invoice_rate,
            )
        )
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
            # Public, test-only key: default mock API/worker processes must share an
            # audit anchor across restarts. Never used to construct a live provider.
            mock_signer = signer or EIP712PermitSigner("0x" + "01".zfill(64))
            payment_provider = MockPaymentProvider(store, signer=mock_signer)
    if signer is None:
        signer = getattr(payment_provider, "signer", None)
    if signer is None:
        # A throwaway signer keeps the non-payment demo constructible; it cannot authorize a payment.
        signer = EIP712PermitSigner("0x" + "01".zfill(64))

    retired = tuple(getattr(settings, "permit_signing_retired_addresses", ()) or ())
    if settings.payment_provider == "mock" and not retired:
        retired = (
            "0x1adA8458F97B5C14Ed9bd348befaf5028F444249",
            "0x05126eA45959249eA33ef8998EB71698c01ABd2b",
        )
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
        signer,
        policy,
        settings,
        screener=build_screening_provider(settings, store),
    )
