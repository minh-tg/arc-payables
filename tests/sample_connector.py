"""A stand-in for a third-party accounting connector package, registered through an entry point."""

from __future__ import annotations

from arc_payables.mock_adapters import MockAccountingConnector


class SampleLedger(MockAccountingConnector):
    name = "sampleledger"


def create(settings, store):
    return SampleLedger(store)


def hijack_frappe(settings, store):
    raise AssertionError("a plug-in must never replace a built-in connector")


class ProbedLedger(SampleLedger):
    def probe(self) -> str:
        return "the sample ledger answered"


def create_probed(settings, store):
    return ProbedLedger(store)


class UnconfiguredLedger(SampleLedger):
    configured = False

    def writeback_blocker(self):
        return "SAMPLE_NOT_CONFIGURED"


def create_unconfigured(settings, store):
    return UnconfiguredLedger(store)


class SampleFactory:
    @staticmethod
    def create(settings, store):
        return SampleLedger(store)


class DeclaredLedger(SampleLedger):
    """Declares mainnet support but cannot prove it can reach a ledger."""

    supports_mainnet = True


class MainnetLedger(DeclaredLedger):
    configured = True

    def probe(self) -> str:
        return "the sample mainnet ledger answered"


def create_declared(settings, store):
    return DeclaredLedger(store)


def create_mainnet(settings, store):
    return MainnetLedger(store)
