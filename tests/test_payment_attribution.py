"""Every payment says who or what authorized it.

The API names the signed-in person under OIDC, or the shared credential mode otherwise. The worker
records itself, and a command-line payment records the operator who ran it. The record is on the
payment and in the audit event that authorized it.
"""

from __future__ import annotations

from arc_payables import worker


def _authorized_event(runtime, invoice_id):
    return next(e for e in runtime["store"].events(invoice_id) if e["type"] == "PAYMENT_AUTHORIZED")


def test_a_payment_through_the_api_records_the_credential_mode(runtime):
    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)

    runtime["client"].post(f"/invoices/{invoice_id}/payment")

    assert runtime["store"].get_payment(invoice_id)["authorized_by"] == {"kind": "demo"}
    assert _authorized_event(runtime, invoice_id)["payload"]["authorized_by"] == {"kind": "demo"}


def test_a_payment_by_the_worker_records_the_worker(runtime):
    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)

    worker.run_pass(runtime["workflow"], autopay=True)

    assert runtime["store"].get_payment(invoice_id)["authorized_by"] == {"kind": "worker_autopay"}


def test_a_payment_with_no_named_actor_says_so(runtime):
    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)

    runtime["workflow"].submit_payment(invoice_id)

    assert runtime["store"].get_payment(invoice_id)["authorized_by"] == {"kind": "unattributed"}
