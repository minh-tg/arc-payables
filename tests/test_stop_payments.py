"""Stopping all payments works with every payment provider, and starting again is an approver's decision."""

from __future__ import annotations

import contextlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from test_console_operations import KEY, _app
from test_oidc_auth import desk as desk  # noqa: F401
from test_oidc_auth import signed
from test_worker import _extra_eligible_invoice, _step

from arc_payables import worker
from arc_payables.alerting import evaluate_alerts
from arc_payables.attention import build_attention
from arc_payables.domain import PAYMENTS_STOPPED, PaymentStatus, PaymentSubmission
from arc_payables.metrics import collect, render
from arc_payables.service import WITHHELD_SCREENING, WITHHELD_STOPPED, WorkflowError

DANA = {"reviewer": "Dana"}


def _event_types(store, invoice_id=None):
    with store._connect() as connection:
        rows = connection.execute(
            "SELECT event_type FROM audit_events WHERE invoice_id IS ? ORDER BY id", (invoice_id,)
        )
        return [row["event_type"] for row in rows]


def _sent(runtime):
    return [r for r in runtime["payment"]._payments_by_id.values() if r.status == PaymentStatus.CONFIRMED]


def test_nothing_is_authorized_while_payments_are_stopped(runtime):
    workflow, invoice_id = runtime["workflow"], runtime["legitimate_id"]
    workflow.evaluate(invoice_id)
    assert workflow.stop_payments(DANA) == 0
    with pytest.raises(WorkflowError) as refused:
        workflow.submit_payment(invoice_id)
    assert (refused.value.status_code, refused.value.code) == (409, "payments_stopped")
    assert workflow.store.get_payment(invoice_id) is None
    assert workflow.get_invoice(invoice_id)["next_actions"][0]["action"] == "allow_payments"

    assert workflow.allow_payments(DANA) is None
    assert workflow.submit_payment(invoice_id)["state"] == "ERP_RECORDED"
    assert _event_types(workflow.store) == ["PAYMENTS_STOPPED", "PAYMENTS_ALLOWED"]
    assert workflow.store.verify_audit_chain()["ok"]


def test_a_stop_during_the_checks_is_seen_by_the_step_that_authorizes(runtime, monkeypatch):
    workflow, invoice_id = runtime["workflow"], runtime["legitimate_id"]
    workflow.evaluate(invoice_id)
    sign = workflow.signer.sign

    def stop_then_sign(permit):
        workflow.stop_payments(DANA)
        return sign(permit)

    monkeypatch.setattr(workflow.signer, "sign", stop_then_sign)
    with pytest.raises(WorkflowError) as refused:
        workflow.submit_payment(invoice_id)
    assert refused.value.code == "payments_stopped"
    assert workflow.store.get_payment(invoice_id) is None


def _stop_while_sending(runtime, monkeypatch):
    """Stop after the payment is authorized and handed to the provider, before the money moves."""
    workflow, invoice_id = runtime["workflow"], runtime["legitimate_id"]
    runtime["payment"].approve_fee_units = 700
    submit = runtime["payment"].submit_authorized
    started = []

    def slow(payment, on_transaction=None, may_send=None):
        def stopping(stage, operation):
            if stage == "approve" and not started:
                started.append(workflow.stop_payments(DANA))
            on_transaction(stage, operation)

        return submit(payment, on_transaction=stopping, may_send=may_send)

    monkeypatch.setattr(runtime["payment"], "submit_authorized", slow)
    workflow.evaluate(invoice_id)
    held = workflow.submit_payment(invoice_id)
    assert started == [1]
    return workflow, invoice_id, held


def test_a_payment_that_is_being_sent_is_held_and_goes_out_later(runtime, monkeypatch):
    workflow, invoice_id, held = _stop_while_sending(runtime, monkeypatch)
    payment = workflow.store.get_payment(invoice_id)
    assert (held["state"], payment["withheld_reason"]) == ("NEEDS_RECONCILIATION", WITHHELD_STOPPED)
    assert payment["fee_breakdown"] == {"approve": 700}
    assert "all payments are stopped" in held["next_actions"][0]["reason"]
    assert not _sent(runtime)

    # Asking again changes nothing while the stop stands, and it no longer counts as started.
    assert workflow.reconcile_payment(invoice_id)["state"] == "NEEDS_RECONCILIATION"
    assert not _sent(runtime)
    assert workflow.stop_payments(DANA) == 0

    workflow.allow_payments(DANA)
    assert workflow.reconcile_payment(invoice_id)["state"] == "ERP_RECORDED"
    assert len(_sent(runtime)) == 1


def test_a_second_stop_during_the_resend_holds_it_again(runtime, monkeypatch):
    workflow, invoice_id, _held = _stop_while_sending(runtime, monkeypatch)
    submit = runtime["payment"].submit_authorized

    def stopped_again(payment, on_transaction=None, may_send=None):
        workflow.stop_payments(DANA)
        return submit(payment, on_transaction=on_transaction, may_send=may_send)

    workflow.allow_payments(DANA)
    monkeypatch.setattr(runtime["payment"], "submit_authorized", stopped_again)
    workflow.reconcile_payment(invoice_id)
    assert workflow.store.get_payment(invoice_id)["withheld_reason"] == WITHHELD_STOPPED
    assert not _sent(runtime)


def test_a_held_payment_is_checked_again_before_it_goes_out(runtime, monkeypatch):
    workflow, invoice_id, _held = _stop_while_sending(runtime, monkeypatch)
    recipient = workflow.store.get_payment(invoice_id)["permit"]["recipient"]
    workflow.store.seed_fixture("screening", recipient.lower(), {"status": "FLAGGED"})
    workflow.allow_payments(DANA)
    workflow.reconcile_payment(invoice_id)
    assert workflow.store.get_payment(invoice_id)["withheld_reason"] == WITHHELD_SCREENING
    assert not _sent(runtime)


def test_nothing_goes_out_after_a_stop_during_sixteen_simultaneous_requests(runtime):
    workflow = runtime["workflow"]
    invoices = [runtime["legitimate_id"], *(_extra_eligible_invoice(runtime, f"PINV-S{n}") for n in range(3))]
    for invoice_id in invoices:
        workflow.evaluate(invoice_id)
    moved: dict[str, float] = {}
    provider = runtime["payment"]
    submit = provider.submit_authorized

    def recorded(payment, on_transaction=None, may_send=None):
        def asked():
            time.sleep(0.02)  # Widens the moment between being authorized and being sent.
            return may_send()

        result = submit(payment, on_transaction=on_transaction, may_send=asked)
        if result.status == PaymentStatus.CONFIRMED:
            # Two requests can carry the same permit, and the second one is told that it is already paid.
            moved.setdefault(payment["payment_id"], time.monotonic())
        return result

    provider.submit_authorized = recorded
    ready = threading.Barrier(17)

    def pay(number):
        ready.wait()
        for _ in range(4):
            try:
                workflow.submit_payment(invoices[number % len(invoices)])
            except WorkflowError:
                pass

    with ThreadPoolExecutor(17) as pool:
        requests = [pool.submit(pay, number) for number in range(16)]
        ready.wait()
        time.sleep(0.05)
        started = workflow.stop_payments(DANA)
        stopped_at, moved_by_then = time.monotonic(), len(moved)
        for request in requests:
            request.result()

    # The one that had already passed the last check may still arrive, and the stop said so.
    late = [at for at in moved.values() if at > stopped_at]
    assert len(late) <= started <= 1
    assert len(moved) - moved_by_then <= started
    sent = provider.submission_calls
    for invoice_id in invoices:
        with (
            pytest.raises(WorkflowError) if workflow.store.get_payment(invoice_id) is None else contextlib.nullcontext()
        ):
            workflow.submit_payment(invoice_id)
    assert (provider.submission_calls, len(_sent(runtime))) == (sent, len(moved))


def test_the_worker_pays_nothing_and_does_not_call_it_a_failure(runtime):
    workflow = runtime["workflow"]
    workflow.evaluate(runtime["legitimate_id"])
    workflow.stop_payments(DANA)
    report = worker.run_pass(workflow, autopay=True)
    step = _step(report, "autopay")
    assert (step.ok, step.acted, step.detail["stopped_reason"]) == (True, 0, "payments_stopped")
    assert workflow.store.get_payment(runtime["legitimate_id"]) is None


def test_a_stop_shows_in_the_list_the_metrics_and_the_alerts(runtime):
    workflow = runtime["workflow"]

    def codes():
        snapshot = collect(workflow)
        alerts = evaluate_alerts(outcome="ok", consecutive_failures=0, snapshot=snapshot, settings=workflow.settings)
        return (
            "payments_stopped" in {item["code"] for item in build_attention(workflow)["items"]},
            "arc_payables_payments_stopped 1" in render(snapshot),
            "payments_stopped" in {alert.code for alert in alerts},
        )

    assert codes() == (False, False, False)
    workflow.stop_payments(DANA)
    assert codes() == (True, True, True)


# --------------------------------------------------------------------------------------
# Who may stop, and who may start again
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "stops", "starts"),
    [("operator", 200, 403), ("approver", 200, 200), ("admin", 200, 403), ("payer", 403, 403), ("reader", 403, 403)],
)
def test_who_may_stop_and_start(desk, role, stops, starts):  # noqa: F811
    client = signed(desk, role)
    assert client.post("/guard/pause").status_code == stops
    desk[0].state.workflow.stop_payments(DANA)
    assert client.post("/guard/unpause").status_code == starts
    assert (desk[0].state.store.payments_stop() is None) is (starts == 200)


def test_two_different_people_have_to_agree_with_the_second_approver_rule(desk):  # noqa: F811
    app, settings, _provider = desk
    settings.oidc_subject_roles["second"] = ("approver",)
    settings.second_approver_from_usdc = Decimal(5000)
    operator, first, second = (signed(desk, who) for who in ("operator", "approver", "second"))
    assert operator.post("/guard/pause").json()["paused"] is True

    assert first.post("/guard/unpause").json()["waiting_for_second_person"] is True
    again = first.post("/guard/unpause")
    assert (again.status_code, again.json()["error"]["code"]) == (409, "second_approver_needed")
    guard = operator.get("/setup").json()["guard"]
    assert (guard["paused"], guard["stopped_by"], guard["start_agreed_by"]) == (True, "operator", ["approver"])

    # Stopping again takes the first agreement back, so both have to agree once more.
    operator.post("/guard/pause")
    assert second.post("/guard/unpause").json()["paused"] is True
    assert first.post("/guard/unpause").json()["paused"] is False
    assert app.state.store.payments_stop() is None


def test_an_agreement_ends_when_that_person_loses_access(desk):  # noqa: F811
    app, settings, _provider = desk
    settings.oidc_subject_roles["second"] = ("approver",)
    settings.second_approver_from_usdc = Decimal(0)
    app.state.workflow.stop_payments(DANA)
    signed(desk, "approver").post("/guard/unpause")
    app.state.store.auth_revoke_subject(settings.oidc_issuer, "approver", "admin", int(time.time()))
    assert signed(desk, "second").post("/guard/unpause").json()["paused"] is True
    assert app.state.store.payments_stop()["start_agreed_by"][0]["reviewer_identity"]["subject"] == "second"


def test_an_agreement_ends_when_that_person_is_no_longer_an_approver(desk):  # noqa: F811
    app, settings, _ = desk
    settings.second_approver_from_usdc = Decimal(300)
    settings.oidc_subject_roles["checker"] = ("approver",)
    settings.oidc_subject_roles["third"] = ("approver",)
    signed(desk, "approver").post("/guard/pause")
    assert signed(desk, "approver").post("/guard/unpause").json()["waiting_for_second_person"] is True
    settings.oidc_subject_roles["approver"] = ("reader",)

    assert signed(desk, "reader").get("/setup").json()["guard"]["start_agreed_by"] == []
    alone = signed(desk, "checker").post("/guard/unpause").json()
    assert (alone["paused"], alone.get("waiting_for_second_person")) == (True, True)
    assert signed(desk, "third").post("/guard/unpause").json()["paused"] is False
    assert app.state.store.payments_stop() is None


def test_with_shared_keys_starting_again_takes_the_approval_token(tmp_path):
    client, _ = _app(tmp_path, approval_token="approve-key")
    assert client.post("/guard/pause", headers=KEY).status_code == 200
    assert client.post("/guard/unpause", headers=KEY).status_code == 401
    token = {**KEY, "X-Approval-Token": "approve-key"}
    assert client.post("/guard/unpause", headers=token).status_code == 422
    assert client.post("/guard/unpause", headers=token, json=DANA).json()["paused"] is False


def test_without_an_approval_token_the_second_approver_rule_still_needs_two_names(tmp_path):
    client, _ = _app(tmp_path, second_approver_from_usdc=Decimal(0))
    client.post("/guard/pause", headers=KEY)
    assert client.post("/guard/unpause", headers=KEY).status_code == 422
    assert client.post("/guard/unpause", headers=KEY, json=DANA).json()["paused"] is True
    assert client.post("/guard/unpause", headers=KEY, json={"reviewer": " dana "}).status_code == 409
    assert client.post("/guard/unpause", headers=KEY, json={"reviewer": "Kim"}).json()["paused"] is False


def test_a_stop_survives_a_restart_and_reaches_every_process(tmp_path):
    client, app = _app(tmp_path)
    client.post("/guard/pause", headers=KEY)
    from arc_payables.api import create_app

    restarted = TestClient(create_app(settings=app.state.settings))
    assert restarted.get("/setup", headers=KEY).json()["guard"]["paused"] is True


@pytest.mark.parametrize(
    ("path", "code"), [("/guard/pause", "payments_stopped"), ("/guard/unpause", "payments_allowed")]
)
def test_someone_is_told_at_once(tmp_path, monkeypatch, path, code):
    from arc_payables import alerting

    told = []
    monkeypatch.setattr(alerting.WebhookSink, "_http_post", lambda self, url, payload: told.append(payload))
    client, app = _app(tmp_path, alert_webhook_url="https://hooks.example.test/secret")
    app.state.workflow.stop_payments(DANA)
    client.post(path, headers=KEY)
    assert [alert["code"] for payload in told for alert in payload["alerts"]] == [code]


def test_the_button_leaves_the_contract_alone_and_says_when_it_is_paused(tmp_path, monkeypatch):
    """The contract's pause key belongs outside this app, so allowing payments here must not end that pause."""
    client, app = _app(tmp_path)
    monkeypatch.setattr(app.state.workflow.payment_provider, "guard_limits", lambda: {"paused": 1}, raising=False)
    assert client.post("/guard/unpause", headers=KEY).json()["paused"] is False
    guard = client.get("/setup", headers=KEY).json()["guard"]
    assert (guard["paused"], guard["contract_paused"]) == (False, True)


def test_turning_the_second_approver_rule_off_counts_the_agreement_already_given(runtime):
    workflow = runtime["workflow"]
    workflow.settings.second_approver_from_usdc = Decimal(0)
    workflow.stop_payments(DANA)
    assert workflow.allow_payments(DANA) is not None
    workflow.settings.second_approver_from_usdc = None
    assert workflow.allow_payments(DANA) is None


def test_a_stop_does_not_overwrite_a_payment_another_request_already_sent(runtime, monkeypatch):
    """Two requests hold the same permit. One pays, then someone stops, then the other one asks."""
    workflow, invoice_id = runtime["workflow"], runtime["legitimate_id"]
    submit = runtime["payment"].submit_authorized
    workflow.evaluate(invoice_id)

    def paid_by_another_request(payment, on_transaction=None, may_send=None):
        monkeypatch.setattr(runtime["payment"], "submit_authorized", submit)
        assert workflow._send_existing_permit(workflow._invoice_or_404(invoice_id), payment)["state"] == "ERP_RECORDED"
        workflow.stop_payments(DANA)
        assert may_send() is False
        return PaymentSubmission(PaymentStatus.NOT_FOUND, failure_code=PAYMENTS_STOPPED)

    monkeypatch.setattr(runtime["payment"], "submit_authorized", paid_by_another_request)
    assert workflow.submit_payment(invoice_id)["state"] == "ERP_RECORDED"
    assert workflow.store.get_payment(invoice_id)["confirmation_status"] == "CONFIRMED"
