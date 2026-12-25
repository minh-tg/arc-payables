"""A definite failure is not the end of an invoice.

Running out of gas, a paused guard or a reverted call leaves FAILED. The invoice could never be paid
afterwards, because one payment row per invoice was the whole model. A new attempt is allowed only
once the failed permit can no longer settle: it has expired past the margin and the provider still
reports it unused. The failed attempt stays in the settlement log and the audit chain.
"""

from __future__ import annotations

import time
from decimal import Decimal

import pytest

from arc_payables import worker
from arc_payables.domain import WorkflowState


def _fail_first_attempt(runtime) -> str:
    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)
    runtime["payment"].failure_mode = "insufficient_balance"
    runtime["workflow"].submit_payment(invoice_id)
    runtime["payment"].failure_mode = None
    assert runtime["store"].get_payment(invoice_id)["state"] == WorkflowState.FAILED.value
    return invoice_id


def _expire_permit(runtime, invoice_id: str) -> None:
    payment = runtime["store"].get_payment(invoice_id)
    permit = dict(payment["permit"])
    permit["expiry"] = int(time.time()) - runtime["settings"].permit_expiry_margin_seconds - 1
    runtime["store"].update_payment(invoice_id, {"permit": permit}, payment["state"], "TEST_SETUP")


def test_a_new_attempt_waits_until_the_failed_permit_cannot_settle(runtime):
    invoice_id = _fail_first_attempt(runtime)
    runtime["workflow"].evaluate(invoice_id)

    response = runtime["client"].post(f"/invoices/{invoice_id}/payment")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "failed_permit_still_valid"


def test_an_invoice_whose_payment_failed_can_be_paid_with_a_new_permit(runtime):
    invoice_id = _fail_first_attempt(runtime)
    failed_id = runtime["store"].get_payment(invoice_id)["payment_id"]
    _expire_permit(runtime, invoice_id)

    evaluated = runtime["workflow"].evaluate(invoice_id)
    assert evaluated["decision"]["action"] == "PAY_NOW"
    assert evaluated["state"] == WorkflowState.ELIGIBLE.value

    paid = runtime["workflow"].submit_payment(invoice_id)

    payment = runtime["store"].get_payment(invoice_id)
    assert paid["state"] == WorkflowState.ERP_RECORDED.value
    assert payment["payment_id"] != failed_id
    assert [attempt["payment_id"] for attempt in runtime["store"].payment_attempts(invoice_id)] == [failed_id]
    log = runtime["client"].get("/payments").json()
    assert {row["outcome"]["code"] for row in log["payments"]} == {"settled_and_recorded", "failed"}
    authorized = [event for event in runtime["store"].events(invoice_id) if event["type"] == "PAYMENT_AUTHORIZED"]
    assert len(authorized) == 2


def test_a_failed_record_the_provider_reports_settled_is_resumed_not_repaid(runtime):
    invoice_id = _fail_first_attempt(runtime)
    _expire_permit(runtime, invoice_id)
    payment = runtime["store"].get_payment(invoice_id)
    from arc_payables.domain import PaymentStatus, PaymentSubmission

    runtime["payment"]._payments_by_id[payment["payment_id"]] = PaymentSubmission(
        PaymentStatus.CONFIRMED, "0x" + "ab" * 32, "mock-op"
    )
    calls = runtime["payment"].submission_calls

    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)

    assert runtime["store"].get_payment(invoice_id)["payment_id"] == payment["payment_id"]
    assert runtime["store"].get_payment(invoice_id)["confirmation_status"] == "CONFIRMED"
    assert runtime["store"].payment_attempts(invoice_id) == []
    assert runtime["payment"].submission_calls == calls


def test_autopay_never_retries_a_failed_payment_by_itself(runtime):
    invoice_id = _fail_first_attempt(runtime)
    _expire_permit(runtime, invoice_id)
    calls = runtime["payment"].submission_calls

    worker.run_pass(runtime["workflow"], autopay=True)

    assert runtime["payment"].submission_calls == calls
    assert runtime["store"].get_payment(invoice_id)["state"] == WorkflowState.FAILED.value


def _uncertain_then_reported_failed(runtime) -> str:
    """A submission whose outcome was unknown, which the provider later reports as failed."""
    from arc_payables.domain import PaymentStatus, PaymentSubmission

    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)
    provider = runtime["payment"]
    real_submit = provider.submit_authorized

    def outage(*_args, **_kwargs):
        raise RuntimeError("rpc timeout")

    provider.submit_authorized = outage
    runtime["workflow"].submit_payment(invoice_id)
    provider.submit_authorized = real_submit
    payment_id = runtime["store"].get_payment(invoice_id)["payment_id"]
    provider._payments_by_id[payment_id] = PaymentSubmission(PaymentStatus.FAILED, failure_code="CIRCLE_FAILED")
    worker.run_pass(runtime["workflow"])
    return invoice_id


def test_a_payment_reconciled_to_failed_is_recorded_as_failed(runtime):
    invoice_id = _uncertain_then_reported_failed(runtime)

    payment = runtime["store"].get_payment(invoice_id)
    assert payment["state"] == WorkflowState.FAILED.value
    assert payment["confirmation_status"] == "FAILED"


def test_a_payment_reconciled_to_failed_can_be_retried_and_the_worker_leaves_it_alone(runtime):
    invoice_id = _uncertain_then_reported_failed(runtime)
    _expire_permit(runtime, invoice_id)
    calls = runtime["payment"].submission_calls

    report = worker.run_pass(runtime["workflow"])
    assert next(step for step in report.steps if step.name == "reconcile").examined == 0
    assert runtime["payment"].submission_calls == calls

    runtime["workflow"].evaluate(invoice_id)
    assert runtime["workflow"].submit_payment(invoice_id)["payment"]["confirmation_status"] == "CONFIRMED"


def test_a_failed_row_left_with_a_stale_status_by_an_earlier_release_does_not_block_its_retry(runtime):
    invoice_id = _fail_first_attempt(runtime)
    payment = runtime["store"].get_payment(invoice_id)
    runtime["store"].update_payment(invoice_id, {"confirmation_status": "UNCERTAIN"}, payment["state"], "TEST_SETUP")
    _expire_permit(runtime, invoice_id)

    runtime["workflow"].evaluate(invoice_id)
    assert runtime["workflow"].submit_payment(invoice_id)["payment"]["confirmation_status"] == "CONFIRMED"


def test_reconcile_never_authorizes_a_new_attempt(runtime):
    """Reconcile asks what became of an existing payment. Only POST /payment issues a new permit."""
    invoice_id = _fail_first_attempt(runtime)
    failed_id = runtime["store"].get_payment(invoice_id)["payment_id"]
    _expire_permit(runtime, invoice_id)
    runtime["workflow"].evaluate(invoice_id)
    calls = runtime["payment"].submission_calls

    response = runtime["client"].post(f"/invoices/{invoice_id}/payment/reconcile")

    assert response.status_code == 200
    assert response.json()["payment"]["payment_id"] == failed_id
    assert runtime["payment"].submission_calls == calls
    assert runtime["store"].payment_attempts(invoice_id) == []


def test_reconcile_without_a_payment_is_refused(runtime):
    response = runtime["client"].post(f"/invoices/{runtime['legitimate_id']}/payment/reconcile")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "no_payment_to_reconcile"


def _paid_on_second_attempt(runtime) -> str:
    invoice_id = _fail_first_attempt(runtime)
    _expire_permit(runtime, invoice_id)
    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)
    return invoice_id


def test_filtering_the_log_by_failure_still_shows_a_failure_a_later_attempt_replaced(runtime):
    _paid_on_second_attempt(runtime)

    failed = runtime["client"].get("/payments", params={"confirmation": "FAILED"}).json()
    confirmed = runtime["client"].get("/payments", params={"confirmation": "CONFIRMED"}).json()

    assert [row["outcome"]["code"] for row in failed["payments"]] == ["failed"]
    assert [row["outcome"]["code"] for row in confirmed["payments"]] == ["settled_and_recorded"]
    export = runtime["client"].get("/payments/export", params={"confirmation": "FAILED"}).text
    assert len(export.strip().splitlines()) == 2  # header plus the archived failure


def test_metrics_keep_the_fee_and_failure_of_a_replaced_attempt(runtime):
    from arc_payables.metrics import collect

    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)
    runtime["payment"].approve_fee_units = 7_000
    runtime["payment"].failure_mode = "reverted"
    runtime["workflow"].submit_payment(invoice_id)
    runtime["payment"].failure_mode = None
    before = collect(runtime["workflow"])
    assert before["payment_confirmations"] == {"FAILED": 1}

    _expire_permit(runtime, invoice_id)
    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)
    after = collect(runtime["workflow"])

    assert after["payment_confirmations"] == {"FAILED": 1, "CONFIRMED": 1}
    settled_fee = runtime["store"].get_payment(invoice_id)["fee_units"]
    assert after["payment_fee_usdc_total"] == (7_000 + settled_fee) / 10**6


def test_a_retry_the_provider_cannot_resolve_leaves_the_failure_in_place(runtime):
    """An expired permit the provider still calls pending must not re-enter the pending set.

    Rewriting the row as uncertain would make it unresolved again and block every other payment.
    The row stays FAILED and the retry is refused until the provider can answer.
    """
    from arc_payables.domain import PaymentStatus, PaymentSubmission

    invoice_id = _fail_first_attempt(runtime)
    _expire_permit(runtime, invoice_id)
    failed = runtime["store"].get_payment(invoice_id)
    runtime["payment"]._payments_by_id[failed["payment_id"]] = PaymentSubmission(
        PaymentStatus.PENDING, provider_transaction_id="op-1"
    )
    runtime["workflow"].evaluate(invoice_id)

    response = runtime["client"].post(f"/invoices/{invoice_id}/payment")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "failed_attempt_unresolved"
    payment = runtime["store"].get_payment(invoice_id)
    assert payment["state"] == WorkflowState.FAILED.value
    assert payment["confirmation_status"] == "FAILED"
    assert runtime["store"].payment_authorization_revision() == 1


def test_a_late_answer_about_the_old_permit_is_never_written_onto_its_replacement(runtime):
    """Two retries race: one replaces the failed row while the other is still asking about it."""
    from arc_payables.domain import PaymentStatus, PaymentSubmission
    from arc_payables.service import WorkflowError

    invoice_id = _fail_first_attempt(runtime)
    _expire_permit(runtime, invoice_id)
    failed_id = runtime["store"].get_payment(invoice_id)["payment_id"]
    runtime["workflow"].evaluate(invoice_id)
    provider = runtime["payment"]
    real_inspect = provider.inspect_payment
    raced = {"done": False}

    def inspect(payment):
        if payment["payment_id"] == failed_id and not raced["done"]:
            raced["done"] = True
            runtime["workflow"].submit_payment(invoice_id)  # the other request wins and pays
            return PaymentSubmission(PaymentStatus.CONFIRMED, "0x" + "cd" * 32, "old-op")
        return real_inspect(payment)

    provider.inspect_payment = inspect
    with pytest.raises(WorkflowError) as refused:
        runtime["workflow"].submit_payment(invoice_id)
    assert refused.value.code == "payment_attempt_changed"

    replacement = runtime["store"].get_payment(invoice_id)
    assert replacement["payment_id"] != failed_id
    assert replacement["transaction_hash"] != "0x" + "cd" * 32
    assert replacement["confirmation_status"] == "CONFIRMED"


def test_an_attempt_archived_with_a_stale_status_is_logged_as_failed(runtime):
    invoice_id = _fail_first_attempt(runtime)
    payment = runtime["store"].get_payment(invoice_id)
    runtime["store"].update_payment(invoice_id, {"confirmation_status": "UNCERTAIN"}, payment["state"], "TEST_SETUP")
    _expire_permit(runtime, invoice_id)
    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)

    assert [a["confirmation_status"] for a in runtime["store"].payment_attempts(invoice_id)] == ["FAILED"]
    failed = runtime["client"].get("/payments", params={"confirmation": "FAILED"}).json()
    assert [row["outcome"]["code"] for row in failed["payments"]] == ["failed"]


def test_a_replaced_attempt_does_not_add_its_amount_to_the_log_total_again(runtime):
    invoice_id = _paid_on_second_attempt(runtime)
    amount = runtime["workflow"].get_invoice(invoice_id)["invoice"]["amount"]

    log = runtime["client"].get("/payments").json()

    assert log["count"] == 2
    assert log["totals"]["value_usdc"] == amount
    assert [row["replaced"] for row in log["payments"]].count(True) == 1


def test_a_replaced_attempt_can_be_opened_and_verified_by_its_payment_id(runtime):
    invoice_id = _fail_first_attempt(runtime)
    failed_id = runtime["store"].get_payment(invoice_id)["payment_id"]
    _expire_permit(runtime, invoice_id)
    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)

    report = runtime["client"].get(f"/payments/{failed_id}")
    verified = runtime["client"].post(f"/payments/{failed_id}/verify")

    assert report.status_code == 200
    assert report.json()["reference"]["matched_by"] == "payment_id"
    assert report.json()["state"] == WorkflowState.FAILED.value
    assert report.json()["outcome"]["code"] == "failed"
    assert report.json()["replaced"] is True
    assert runtime["client"].get(f"/payments/{invoice_id}").json()["replaced"] is False
    assert verified.status_code == 200


def test_a_provider_operation_of_a_replaced_attempt_is_still_found(runtime):
    invoice_id = _fail_first_attempt(runtime)
    payment = runtime["store"].get_payment(invoice_id)
    runtime["store"].update_payment(invoice_id, {"provider_transaction_id": "op-old"}, payment["state"], "TEST_SETUP")
    _expire_permit(runtime, invoice_id)
    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)

    found = runtime["store"].find_payment_by_operation("op-old")

    assert found is not None and found[0] == invoice_id
    assert found[1]["state"] == WorkflowState.FAILED.value


def test_a_slow_answer_from_a_worker_never_overwrites_the_attempt_that_replaced_it(runtime):
    """The worker asks about attempt 1; meanwhile a person fails it and attempt 2 settles."""
    from arc_payables.domain import PaymentStatus, PaymentSubmission

    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)
    provider = runtime["payment"]
    real_submit = provider.submit_authorized

    def outage(*_args, **_kwargs):
        raise RuntimeError("rpc timeout")

    provider.submit_authorized = outage
    runtime["workflow"].submit_payment(invoice_id)
    provider.submit_authorized = real_submit
    first_id = runtime["store"].get_payment(invoice_id)["payment_id"]
    real_inspect = provider.inspect_payment
    slow = {"pending": True}

    def inspect(payment):
        if payment["payment_id"] == first_id and slow["pending"]:
            slow["pending"] = False
            runtime["store"].update_payment(
                invoice_id, {"confirmation_status": "FAILED"}, WorkflowState.FAILED.value, "TEST_OPERATOR"
            )
            _expire_permit(runtime, invoice_id)
            runtime["workflow"].evaluate(invoice_id)
            runtime["workflow"].submit_payment(invoice_id)
            return PaymentSubmission(PaymentStatus.FAILED, failure_code="LATE_ANSWER", provider_transaction_id="op-1")
        return real_inspect(payment)

    provider.inspect_payment = inspect

    report = worker.run_pass(runtime["workflow"])

    live = runtime["store"].get_payment(invoice_id)
    assert live["payment_id"] != first_id
    assert live["confirmation_status"] == "CONFIRMED"
    assert live.get("failure_code") != "LATE_ANSWER"
    reconcile = next(step for step in report.steps if step.name == "reconcile")
    assert reconcile.detail["refusals"] == {"payment_attempt_changed": 1}


def test_the_csv_export_marks_which_row_was_replaced(runtime):
    import csv
    import io

    _paid_on_second_attempt(runtime)

    rows = list(csv.DictReader(io.StringIO(runtime["client"].get("/payments/export").text)))

    assert sorted(row["attempt"] for row in rows) == ["live", "replaced"]
    assert sum(float(row["amount_usdc"]) for row in rows if row["attempt"] == "live") == float(rows[0]["amount_usdc"])


def test_next_actions_after_a_failure_follow_the_new_decision(runtime):
    invoice_id = _fail_first_attempt(runtime)
    assert [a["action"] for a in runtime["workflow"].get_invoice(invoice_id)["next_actions"]] == ["evaluate"]
    _expire_permit(runtime, invoice_id)

    runtime["workflow"].settings.max_invoice_usdc = Decimal("1")
    escalated = runtime["workflow"].evaluate(invoice_id)
    assert escalated["decision"]["action"] == "ESCALATE"
    assert [a["action"] for a in escalated["next_actions"]] == ["review"]

    runtime["workflow"].settings.max_invoice_usdc = Decimal("1000")
    eligible = runtime["workflow"].evaluate(invoice_id)
    assert [a["action"] for a in eligible["next_actions"]] == ["authorize_payment"]


def test_a_failed_invoice_that_escalates_gets_an_exception_case(runtime):
    invoice_id = _fail_first_attempt(runtime)
    runtime["workflow"].settings.max_invoice_usdc = Decimal("1")

    runtime["workflow"].evaluate(invoice_id)

    case = runtime["workflow"].get_case(invoice_id)
    assert case is not None and case["status"] == "open"
    assert [item["check_code"] for item in case["items"]] == ["amount_limit"]


def test_a_failed_invoice_stays_in_the_attention_list_after_it_is_evaluated_again(runtime):
    invoice_id = _fail_first_attempt(runtime)
    runtime["workflow"].evaluate(invoice_id)
    assert runtime["store"].get_state(invoice_id) == WorkflowState.ELIGIBLE.value

    items = runtime["client"].get("/attention").json()["items"]

    failed = next(item for item in items if item["code"] == "invoice_failed")
    assert [row["invoice_id"] for row in failed["detail"]["invoices"]] == [invoice_id]


def test_a_failed_invoice_is_in_the_plan_and_the_forecast_as_owed_but_not_agent_payable(runtime):
    invoice_id = _fail_first_attempt(runtime)
    runtime["workflow"].evaluate(invoice_id)

    plan = runtime["client"].get("/plan").json()
    forecast = runtime["client"].get("/forecast").json()

    excluded = {row["invoice_id"]: row for row in plan["excluded"]}
    assert "retry_requires_person" in excluded[invoice_id]["reasons"]
    owed = {row["invoice_id"]: row for row in forecast["obligations"]}
    assert owed[invoice_id]["payable_by_agent"] is False


def test_a_failed_invoice_still_blocks_a_duplicate_numbered_invoice(runtime):
    """A failed payment leaves the bill owed and retryable, so a second copy must not be paid."""
    import uuid as _uuid
    from dataclasses import replace

    invoice_id = _fail_first_attempt(runtime)
    original = runtime["store"].get_invoice(invoice_id)
    copy = replace(original, id=str(_uuid.uuid4()), invoice_number=original.invoice_number.lower().replace("-", " "))
    copy_id = runtime["workflow"].create_invoice(copy, str(_uuid.uuid4()))[0].id

    decision = runtime["workflow"].evaluate(copy_id)["decision"]

    assert decision["action"] != "PAY_NOW"
    assert "duplicate_number_same_supplier" in [c["code"] for c in decision["policy_checks"] if not c["passed"]]


def test_a_failed_invoice_can_be_relinked_to_its_accounting_record(runtime):
    """Correcting the ERP link is part of fixing a failure; only a live payment forbids it."""
    invoice_id = _fail_first_attempt(runtime)
    purchase_invoice_id = runtime["store"].get_invoice(invoice_id).purchase_invoice_id

    result = runtime["workflow"].link_to_purchase_invoice(invoice_id, purchase_invoice_id, "controller")

    assert result["decision"]["action"] == "PAY_NOW"


def test_an_invoice_with_a_live_payment_still_cannot_be_relinked(runtime):
    from arc_payables.service import WorkflowError

    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)

    with pytest.raises(WorkflowError) as refused:
        runtime["workflow"].link_to_purchase_invoice(
            invoice_id, runtime["store"].get_invoice(invoice_id).purchase_invoice_id, "controller"
        )
    assert refused.value.code == "invoice_already_settled"


def test_a_failure_a_retry_closed_does_not_count_as_needing_attention(runtime):
    _paid_on_second_attempt(runtime)

    totals = runtime["client"].get("/payments").json()["totals"]

    assert totals["failed"] == 0
    assert totals["replaced_failures"] == 1


def test_the_link_changes_only_once_the_failed_payment_is_dead(runtime):
    """Otherwise the first bill could be imported again and paid a second time."""
    from arc_payables.domain import PaymentStatus, PaymentSubmission
    from arc_payables.service import WorkflowError

    store, workflow = runtime["store"], runtime["workflow"]
    invoice_id = _fail_first_attempt(runtime)
    bill = store.get_invoice(invoice_id).purchase_invoice_id
    store.seed_fixture("erp_payable", "PINV-OTHER", {**runtime["accounting"].payable(bill), "invoice_id": "PINV-OTHER"})

    def refused():
        with pytest.raises(WorkflowError) as error:
            workflow.link_to_purchase_invoice(invoice_id, "PINV-OTHER", "controller")
        assert store.get_invoice(invoice_id).purchase_invoice_id == bill
        return error.value.code

    assert refused() == "failed_permit_still_valid"
    _expire_permit(runtime, invoice_id)
    payment = store.get_payment(invoice_id)
    runtime["payment"]._payments_by_id[payment["payment_id"]] = PaymentSubmission(
        PaymentStatus.CONFIRMED, "0x" + "ab" * 32, "mock-op"
    )
    assert refused() == "invoice_already_settled"
    # What was paid is booked on the bill it was paid for.
    assert store.get_payment(invoice_id)["state"] == WorkflowState.ERP_RECORDED.value
    assert runtime["accounting"].payable(bill)["status"] == "PAID"


def _settles_after_linking_another_bill(runtime, *, extra_units: int) -> str:
    """The payment counts as failed, the invoice gets another bill, and then the payment turns out to be paid."""
    from arc_payables.domain import PaymentStatus, PaymentSubmission

    store, workflow = runtime["store"], runtime["workflow"]
    invoice_id = _fail_first_attempt(runtime)
    _expire_permit(runtime, invoice_id)
    first = runtime["accounting"].payable(store.get_invoice(invoice_id).purchase_invoice_id)
    lines = [dict(line) for line in first["lines"]]
    lines[0]["amount_units"] += extra_units
    amount = first["amount_units"] + extra_units
    other = {"invoice_id": "PINV-OTHER", "invoice_number": "OTHER-9", "amount_units": amount, "lines": lines}
    store.seed_fixture("erp_payable", "PINV-OTHER", {**first, **other})
    workflow.link_to_purchase_invoice(invoice_id, "PINV-OTHER", "controller")
    payment = store.get_payment(invoice_id)
    runtime["payment"]._payments_by_id[payment["payment_id"]] = PaymentSubmission(
        PaymentStatus.CONFIRMED, "0x" + "ab" * 32, "mock-op"
    )
    return invoice_id


def _assert_left_for_a_person(runtime, invoice_id: str, code: str) -> str:
    from arc_payables.attention import build_attention
    from arc_payables.metrics import collect

    store, workflow = runtime["store"], runtime["workflow"]
    payment = store.get_payment(invoice_id)
    assert runtime["accounting"].entries == {}
    assert (payment["confirmation_status"], payment["erp_status"], payment["erp_error_code"]) == (
        "CONFIRMED",
        "DISABLED",
        code,
    )
    items = {item["code"]: item for item in build_attention(workflow)["items"]}
    assert [row["invoice_id"] for row in items["payments_to_book_by_hand"]["detail"]["payments"]] == [invoice_id]
    assert collect(workflow)["payments_awaiting_ledger"] == 1  # An alert goes by this number.
    # The worker leaves it alone, and a person who presses the button anyway books nothing either.
    before = len(store.events(invoice_id))
    worker.run_pass(workflow)
    assert len(store.events(invoice_id)) == before
    workflow.retry_erp_writeback(invoice_id)
    assert runtime["accounting"].entries == {}
    action = workflow.get_invoice(invoice_id)["next_actions"][0]
    assert action["action"] == "book_by_hand"
    return action["reason"]


@pytest.mark.parametrize("extra_units", [0, 10_000_000])
def test_a_payment_for_another_bill_is_never_booked(runtime, extra_units):
    invoice_id = _settles_after_linking_another_bill(runtime, extra_units=extra_units)

    runtime["workflow"].submit_payment(invoice_id)

    reason = _assert_left_for_a_person(runtime, invoice_id, "PAID_FOR_ANOTHER_BILL")
    assert "250 USDC was made for bill PINV-ACME-2026-001" in reason
    assert "now linked to PINV-OTHER" in reason
    assert runtime["accounting"].payable("PINV-OTHER")["status"] != "PAID"


@pytest.mark.parametrize("fee_units", [0, 20_000])
def test_a_payment_booked_by_hand_is_finished_once_a_person_says_so(runtime, monkeypatch, fee_units):
    from arc_payables.attention import build_attention
    from arc_payables.metrics import collect

    store, client = runtime["store"], runtime["client"]
    invoice_id = _settles_after_linking_another_bill(runtime, extra_units=0)
    url = f"/invoices/{invoice_id}/payment/booked-by-hand"
    assert client.post(url, json={"entry_id": "PAY-7"}).json()["error"]["code"] == "nothing_to_book_by_hand"
    runtime["workflow"].submit_payment(invoice_id)
    payment = store.get_payment(invoice_id)
    store.update_payment(invoice_id, {"fee_units": fee_units}, payment["state"], "TEST_SETUP")
    fees = []
    real = runtime["accounting"].record_fee
    monkeypatch.setattr(
        runtime["accounting"], "record_fee", lambda *given: (fees.append(given[1].fee_units), real(*given))[1]
    )

    action = client.get(f"/invoices/{invoice_id}").json()["next_actions"][0]
    assert (action["method"], action["path"]) == ("POST", url)
    assert "The app does not pay PINV-OTHER any more" in action["reason"]
    assert ("books the network fee itself" in action["reason"]) is bool(fee_units)
    assert client.post(url, json={"entry_id": "  "}).status_code == 422

    done = client.post(url, json={"entry_id": " PAY-7 "})

    assert (done.status_code, done.json()["state"]) == (200, WorkflowState.ERP_RECORDED.value)
    assert store.get_payment(invoice_id)["erp_entry_id"] == "PAY-7"
    assert fees == ([fee_units] if fee_units else [])
    assert "PAY-7" in str([e["payload"] for e in store.events(invoice_id) if e["type"] == "ERP_BOOKED_BY_HAND"])
    assert "payments_to_book_by_hand" not in {i["code"] for i in build_attention(runtime["workflow"])["items"]}
    assert collect(runtime["workflow"])["payments_awaiting_ledger"] == 0
    assert client.post(url, json={"entry_id": "PAY-8"}).status_code == 409
    assert store.get_payment(invoice_id)["erp_entry_id"] == "PAY-7"


def test_a_payment_booked_by_hand_waits_for_a_fee_that_is_not_known_yet(runtime, monkeypatch):
    from arc_payables.domain import PaymentStatus, PaymentSubmission

    store, workflow = runtime["store"], runtime["workflow"]
    invoice_id = _settles_after_linking_another_bill(runtime, extra_units=0)
    workflow.submit_payment(invoice_id)
    monkeypatch.setattr(runtime["accounting"], "requires_measured_fee", True, raising=False)
    store.update_payment(invoice_id, {"fee_units": None}, store.get_payment(invoice_id)["state"], "TEST_SETUP")
    fee = {"units": None}
    monkeypatch.setattr(
        runtime["payment"],
        "inspect_payment",
        lambda _payment: PaymentSubmission(PaymentStatus.CONFIRMED, "0x" + "ab" * 32, "op", fee_units=fee["units"]),
    )

    waiting = workflow.booked_by_hand(invoice_id, "PAY-7")

    assert waiting["state"] == WorkflowState.ERP_PENDING.value
    payment = store.get_payment(invoice_id)
    assert (payment["erp_entry_id"], payment["erp_error_code"]) == ("PAY-7", "NETWORK_FEE_UNAVAILABLE")
    assert worker._needs_writeback(payment, waiting["state"])
    fee["units"] = 20_000
    assert workflow.retry_erp_writeback(invoice_id)["state"] == WorkflowState.ERP_RECORDED.value
    payment = store.get_payment(invoice_id)
    assert (payment["erp_entry_id"], payment["fee_units"], payment["erp_fee_status"]) == ("PAY-7", 20_000, "RECORDED")


def test_linking_while_another_request_confirms_the_payment_is_refused(runtime, monkeypatch):
    from arc_payables.service import WorkflowError
    from arc_payables.store import PaymentAlreadySettled

    invoice_id = _fail_first_attempt(runtime)

    def confirmed_meanwhile(*_args):
        raise PaymentAlreadySettled("confirmed by another request")

    monkeypatch.setattr(runtime["workflow"], "_check_failed_attempt_is_dead", confirmed_meanwhile)
    with pytest.raises(WorkflowError) as refused:
        runtime["workflow"].link_to_purchase_invoice(invoice_id, "PINV-OTHER", "controller")
    assert refused.value.code == "invoice_already_settled"


@pytest.mark.parametrize("extra_units", [0, 10_000_000])
def test_a_payment_for_a_bill_corrected_since_belongs_to_the_corrected_one(runtime, monkeypatch, extra_units):
    """It is the same debt. Saying that the corrected bill is still open would get it paid twice."""
    from dataclasses import replace

    real = runtime["accounting"].import_invoice

    def corrected(bill):
        invoice, evidence = real(bill)
        return invoice, replace(evidence, corrects_invoice_ids=("PINV-BETWEEN", "PINV-ACME-2026-001"))

    monkeypatch.setattr(runtime["accounting"], "import_invoice", corrected)
    invoice_id = _settles_after_linking_another_bill(runtime, extra_units=extra_units)

    paid = runtime["workflow"].submit_payment(invoice_id)

    if extra_units:
        reason = _assert_left_for_a_person(runtime, invoice_id, "PAID_ANOTHER_AMOUNT")
        assert "250 USDC was paid, but the invoice says 260 USDC" in reason
        assert "another way" not in reason
    else:
        assert paid["state"] == WorkflowState.ERP_RECORDED.value
        assert runtime["accounting"].payable("PINV-OTHER")["status"] == "PAID"


def test_a_payment_from_before_the_bill_was_stored_is_compared_by_amount(runtime):
    invoice_id = _settles_after_linking_another_bill(runtime, extra_units=10_000_000)
    _forget_bill(runtime, invoice_id)

    runtime["workflow"].submit_payment(invoice_id)

    reason = _assert_left_for_a_person(runtime, invoice_id, "PAID_ANOTHER_AMOUNT")
    assert "250 USDC was paid, but the invoice says 260 USDC" in reason


def test_a_payment_from_before_the_bill_was_stored_is_booked_when_the_amount_fits(runtime):
    invoice_id = _fail_first_attempt(runtime)
    _forget_bill(runtime, invoice_id)
    payment = runtime["store"].get_payment(invoice_id)
    runtime["store"].update_payment(
        invoice_id,
        {"confirmation_status": "CONFIRMED", "transaction_hash": "0x" + "ab" * 32},
        "CONFIRMED",
        "TEST_SETUP",
    )

    assert runtime["workflow"].retry_erp_writeback(invoice_id)["state"] == WorkflowState.ERP_RECORDED.value
    assert payment["purchase_invoice_id"] is None


def _forget_bill(runtime, invoice_id: str) -> None:
    payment = runtime["store"].get_payment(invoice_id)
    runtime["store"].update_payment(invoice_id, {"purchase_invoice_id": None}, payment["state"], "TEST_SETUP")
