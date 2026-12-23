"""Which key signs the history of a deployment that is set up for real payments."""

from __future__ import annotations

import pytest

from arc_payables.backup import verify_database
from arc_payables.runtime import DisabledPaymentProvider, build_workflow
from arc_payables.security import EIP712PermitSigner, SignerBackendUnavailable
from arc_payables.seed import seed_demo
from arc_payables.settings import Settings
from arc_payables.store import SQLiteEvidenceStore

KEY = "0x" + "11" * 32
PUBLIC_TEST_KEY = "0x" + "01".zfill(64)
LIVE = ["circle", "local"]


def _workflow(tmp_path, provider: str, **settings):
    """A live provider with settings missing, and the two demo invoices in the history."""
    path = tmp_path / "live.sqlite3"
    workflow = build_workflow(Settings(_env_file=None, database_path=path, payment_provider=provider, **settings))
    assert isinstance(workflow.payment_provider, DisabledPaymentProvider)
    seed_demo(workflow.store)
    return workflow


@pytest.mark.parametrize("provider", LIVE)
def test_the_configured_key_signs_before_the_other_payment_settings_are_complete(tmp_path, provider):
    workflow = _workflow(tmp_path, provider, permit_signing_private_key=KEY)
    report = workflow.store.verify_audit_chain(EIP712PermitSigner(KEY).address)
    assert (report["ok"], report["signed"], report["length"]) == (True, 2, 2), report["reason"]


@pytest.mark.parametrize("provider", LIVE)
def test_without_a_key_the_history_is_unsigned_and_says_so(tmp_path, provider):
    workflow = _workflow(tmp_path, provider)
    report = workflow.store.verify_audit_chain()
    assert (report["ok"], report["signed"], report["signature_anchor"]) == (True, 0, "not_configured")
    with pytest.raises(SignerBackendUnavailable, match="No policy signing key"):
        workflow.signer.sign({})


@pytest.mark.parametrize("provider", LIVE)
def test_history_signed_with_the_public_test_key_is_not_accepted(tmp_path, provider):
    forged = SQLiteEvidenceStore(tmp_path / "live.sqlite3", EIP712PermitSigner(PUBLIC_TEST_KEY))
    forged.initialize()
    seed_demo(forged)
    report = _workflow(tmp_path, provider, permit_signing_private_key=KEY).store.verify_audit_chain()
    assert (report["ok"], report["reason"]) == (False, "signature_is_not_from_the_configured_signer")


def test_a_key_that_is_not_the_pinned_one_stops_the_start(tmp_path):
    with pytest.raises(SignerBackendUnavailable, match="does not match PERMIT_SIGNING_ADDRESS"):
        _workflow(tmp_path, "circle", permit_signing_private_key=KEY, permit_signing_address="0x" + "22" * 20)


def _signed_history(tmp_path, key: str) -> None:
    store = SQLiteEvidenceStore(tmp_path / "live.sqlite3", EIP712PermitSigner(key))
    store.initialize()
    seed_demo(store)


@pytest.mark.parametrize("key", [KEY, PUBLIC_TEST_KEY])
def test_a_signed_history_is_not_continued_without_a_key(tmp_path, key):
    """Unsigned entries after signed ones fail the audit check and every backup from then on."""
    _signed_history(tmp_path, key)
    with pytest.raises(SignerBackendUnavailable, match="PERMIT_SIGNING_PRIVATE_KEY"):
        _workflow(tmp_path, "circle")


def test_retired_addresses_without_a_current_key_stop_the_start(tmp_path):
    """Verification would ask for a signature on every entry, and nothing could make one."""
    with pytest.raises(SignerBackendUnavailable, match="PERMIT_SIGNING_PRIVATE_KEY"):
        _workflow(tmp_path, "circle", permit_signing_retired_addresses=("0x" + "22" * 20,))


def test_an_unsigned_history_can_be_backed_up(tmp_path):
    workflow = _workflow(tmp_path, "circle")
    assert verify_database(workflow.store.path)["audit"]["ok"]


@pytest.mark.parametrize("key", ["<key>", "0x1234", "0x" + "00" * 32])
def test_a_malformed_key_is_named_and_not_shown(tmp_path, key):
    with pytest.raises(SignerBackendUnavailable, match="PERMIT_SIGNING_PRIVATE_KEY is not a valid") as refused:
        _workflow(tmp_path, "circle", permit_signing_private_key=key)
    assert key not in str(refused.value)
    assert refused.value.__suppress_context__
