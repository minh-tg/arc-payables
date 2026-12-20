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
