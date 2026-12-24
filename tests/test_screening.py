from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest

from arc_payables.currency import USDCOnlyConverter
from arc_payables.domain import DecisionAction, ScreeningStatus, SupplierRecord, WorkflowState
from arc_payables.mock_adapters import MockAccountingConnector, MockPaymentProvider
from arc_payables.policy import DeterministicPolicy
from arc_payables.screening import (
    ENTITY_QUERY_KEY,
    WALLET_QUERY_KEY,
    FixtureScreeningProvider,
    OpenSanctionsScreener,
    ScreeningResult,
    UnavailableScreeningProvider,
    build_screening_provider,
)
from arc_payables.seed import APPROVED_WALLET, seed_demo
from arc_payables.service import APWorkflow, WorkflowError
from arc_payables.settings import Settings
from arc_payables.store import SQLiteEvidenceStore

SUPPLIER = SupplierRecord(
    id="SUP-ACME-001",
    name="Acme Industrial Supply (Demo)",
    approved_wallet=APPROVED_WALLET,
    wallet_verified=True,
    wallet_version="v1",
    erp_supplier_id="SUP-ACME-001",
)


def _settings(**overrides) -> Settings:
    values = {"_env_file": None, "opensanctions_api_key": "test-opensanctions-key"}
    values.update(overrides)
    return Settings(**values)


def _screener(payload, *, status_code: int = 200, settings=None, record=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if record is not None:
            record.append(request)
        return httpx.Response(status_code, json=payload)

    return OpenSanctionsScreener(
        settings or _settings(),
        httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _results(*rows) -> dict:
    return {
        "responses": {
            ENTITY_QUERY_KEY: {"status": 200, "results": list(rows), "total": {"value": len(rows)}},
            WALLET_QUERY_KEY: {"status": 200, "results": [], "total": {"value": 0}},
        },
        "limit": 5,
    }


def _row(**overrides) -> dict:
    row = {
        "id": "NK-test",
        "caption": "Test Entity",
        "schema": "Company",
        "datasets": ["us_ofac_sdn"],
        "target": False,
        "score": 0.9,
        "match": True,
        "properties": {"topics": ["sanction"]},
    }
    row.update(overrides)
    return row


# --------------------------------------------------------------------------------------
# Request shape and classification
# --------------------------------------------------------------------------------------


def test_screening_sends_apikey_header_and_screens_both_entity_and_wallet():
    requests: list[httpx.Request] = []
    screener = _screener(_results(), record=requests)
    screener.screen(SUPPLIER, APPROVED_WALLET)

    assert len(requests) == 1
    request = requests[0]
    assert request.url.path == "/match/default"
    assert request.headers["authorization"] == "ApiKey test-opensanctions-key"
    body = json.loads(request.content)
    assert body["queries"][ENTITY_QUERY_KEY]["schema"] == "Company"
    assert body["queries"][ENTITY_QUERY_KEY]["properties"]["name"] == [SUPPLIER.name]
    assert body["queries"][WALLET_QUERY_KEY]["schema"] == "CryptoWallet"
    assert body["queries"][WALLET_QUERY_KEY]["properties"]["publicKey"] == [APPROVED_WALLET]
    assert body["limit"] == 5


def test_screening_reports_clear_when_nothing_matches():
    result = _screener(_results()).screen(SUPPLIER, APPROVED_WALLET)
    assert result.status == ScreeningStatus.CLEAR
    assert result.clear and result.matches == ()
    assert result.provider == "opensanctions"


def test_screening_flags_a_risk_topic_match_regardless_of_the_target_flag():
    flagged = _screener(_results(_row(target=False, score=0.91))).screen(SUPPLIER, APPROVED_WALLET)
    assert flagged.status == ScreeningStatus.FLAGGED
    assert flagged.strongest and flagged.strongest.topics == ("sanction",)
    assert "on a sanctions or risk list" in flagged.reason

    target_flagged = _screener(_results(_row(target=True))).screen(SUPPLIER, APPROVED_WALLET)
    assert target_flagged.status == ScreeningStatus.FLAGGED


def test_screening_treats_a_matched_non_risk_entity_as_ambiguous():
    result = _screener(_results(_row(target=False, properties={"topics": ["role.pep"]}))).screen(
        SUPPLIER, APPROVED_WALLET
    )
    assert result.status == ScreeningStatus.INCONCLUSIVE
    assert "Possible match with" in result.reason


def test_screening_treats_a_high_scoring_non_match_as_ambiguous():
    result = _screener(_results(_row(match=False, score=0.72, properties={}))).screen(SUPPLIER, APPROVED_WALLET)
    assert result.status == ScreeningStatus.INCONCLUSIVE
    assert "a review is needed from" in result.reason


def test_screening_ignores_results_below_the_review_threshold():
    result = _screener(_results(_row(match=False, score=0.31, properties={}))).screen(SUPPLIER, APPROVED_WALLET)
    assert result.status == ScreeningStatus.CLEAR
    assert result.response_hash and result.response_hash.startswith("0x")


def test_screening_threshold_is_configurable():
    screener = _screener(
        _results(_row(match=False, score=0.45, properties={})), settings=_settings(opensanctions_review_threshold=0.4)
    )
    assert screener.screen(SUPPLIER, APPROVED_WALLET).status == ScreeningStatus.INCONCLUSIVE


# --------------------------------------------------------------------------------------
# Fail closed
# --------------------------------------------------------------------------------------


def test_screening_fails_closed_without_an_api_key():
    result = OpenSanctionsScreener(_settings(opensanctions_api_key=None)).screen(SUPPLIER, APPROVED_WALLET)
    assert result.status == ScreeningStatus.UNAVAILABLE
    assert "OPENSANCTIONS_API_KEY is not set" in result.reason


@pytest.mark.parametrize(
    ("payload", "status_code", "expected"),
    [
        ({"detail": "boom"}, 500, "HTTP 500"),
        ({"detail": "unauthorized"}, 401, "HTTP 401"),
        ({"unexpected": True}, 200, "unrecognised response body"),
        ({"responses": {ENTITY_QUERY_KEY: {"status": 422, "results": []}}}, 200, "rejected"),
        ({"responses": {}}, 200, f"no result for {ENTITY_QUERY_KEY}, {WALLET_QUERY_KEY}"),
        ({"responses": {ENTITY_QUERY_KEY: {"status": 200, "results": []}}}, 200, f"no result for {WALLET_QUERY_KEY}"),
        ({"responses": {**_results()["responses"], WALLET_QUERY_KEY: {"status": 200}}}, 200, "no result for"),
    ],
)
def test_screening_fails_closed_on_provider_problems(payload, status_code, expected):
    result = _screener(payload, status_code=status_code).screen(SUPPLIER, APPROVED_WALLET)
    assert result.status == ScreeningStatus.UNAVAILABLE
    assert expected in result.reason


@pytest.mark.parametrize("wallet_answer", [None, {"status": 422, "results": []}])
@pytest.mark.parametrize(
    ("row", "status"),
    [(_row(), ScreeningStatus.FLAGGED), (_row(match=False, score=0.6), ScreeningStatus.UNAVAILABLE)],
)
def test_a_sanctions_hit_counts_although_the_wallet_was_not_answered(wallet_answer, row, status):
    payload = _results(row)
    del payload["responses"][WALLET_QUERY_KEY]
    if wallet_answer:
        payload["responses"] = {WALLET_QUERY_KEY: wallet_answer, **payload["responses"]}
    assert _screener(payload).screen(SUPPLIER, APPROVED_WALLET).status == status


def test_screening_fails_closed_on_a_transport_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("no route", request=request)

    screener = OpenSanctionsScreener(_settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    result = screener.screen(SUPPLIER, APPROVED_WALLET)
    assert result.status == ScreeningStatus.UNAVAILABLE
    assert "request failed" in result.reason


def test_unavailable_provider_always_fails_closed():
    result = UnavailableScreeningProvider().screen(SUPPLIER, APPROVED_WALLET)
    assert result.status == ScreeningStatus.UNAVAILABLE


def test_provider_factory_selects_by_configuration():
    with TemporaryDirectory() as tmp:
        store = SQLiteEvidenceStore(Path(tmp) / "s.sqlite3")
        store.initialize()
        assert isinstance(
            build_screening_provider(_settings(screening_provider="opensanctions"), store), OpenSanctionsScreener
        )
        assert isinstance(
            build_screening_provider(_settings(screening_provider="unavailable"), store), UnavailableScreeningProvider
        )
        assert isinstance(
            build_screening_provider(_settings(screening_provider="fixture"), store), FixtureScreeningProvider
        )


# --------------------------------------------------------------------------------------
# Policy integration
# --------------------------------------------------------------------------------------


class _StubScreener:
    name = "stub"

    def __init__(self, result: ScreeningResult):
        self.result = result

    def screen(self, supplier, wallet):
        return self.result


def _workflow(tmp: str, screening: ScreeningResult, **settings_overrides):
    settings = Settings(_env_file=None, database_path=Path(tmp) / "p.sqlite3", **settings_overrides)
    store = SQLiteEvidenceStore(settings.database_path)
    store.initialize()
    legitimate_id, _ = seed_demo(store)
    accounting = MockAccountingConnector(store)
    payment = MockPaymentProvider(store)
    workflow = APWorkflow(
        store,
        accounting,
        payment,
        payment.signer,
        DeterministicPolicy(settings, USDCOnlyConverter("USD")),
        settings,
        screener=_StubScreener(screening),
    )
    return settings, store, payment, workflow, legitimate_id


def _result(status: ScreeningStatus, reason: str = "test result") -> ScreeningResult:
    from arc_payables.screening import ScreeningMatch

    matches = ()
    if status == ScreeningStatus.FLAGGED:
        matches = (
            ScreeningMatch(
                "supplier_entity",
                "NK-1",
                "Blocked Entity",
                "Company",
                0.95,
                True,
                True,
                ("us_ofac_sdn",),
                ("sanction",),
            ),
        )
    elif status == ScreeningStatus.INCONCLUSIVE:
        matches = (
            ScreeningMatch(
                "supplier_entity", "NK-2", "Possible Entity", "Company", 0.8, True, False, ("peps",), ("role.pep",)
            ),
        )
    return ScreeningResult(
        status=status, provider="stub", subject=SUPPLIER.name, wallet=APPROVED_WALLET, matches=matches, reason=reason
    )


def test_clear_screening_allows_payment():
    with TemporaryDirectory() as tmp:
        _settings_, store, payment, workflow, invoice_id = _workflow(tmp, _result(ScreeningStatus.CLEAR))
        assert workflow.evaluate(invoice_id)["decision"]["action"] == DecisionAction.PAY_NOW.value
        assert workflow.submit_payment(invoice_id)["state"] == WorkflowState.ERP_RECORDED.value


def test_flagged_screening_blocks_payment_by_default():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(
            tmp, _result(ScreeningStatus.FLAGGED), approval_token="tok"
        )
        evaluated = workflow.evaluate(invoice_id)
        assert evaluated["decision"]["action"] == DecisionAction.ESCALATE.value
        check = next(item for item in evaluated["decision"]["policy_checks"] if item["code"] == "screening_flagged")
        assert check["requires_human"] and not check["overridable"]
        # There is no record to correct here, and the only setting involved loosens screening.
        reason = evaluated["decision"]["reason"].lower()
        assert reason.startswith("do not pay") and "correct" not in reason and "setting" not in reason
        with pytest.raises(WorkflowError) as error:
            workflow.approve(
                invoice_id,
                {
                    "reviewer": "ap",
                    "approved": True,
                    "note": "cleared out of band",
                    "acknowledged_checks": ["screening_flagged"],
                },
            )
        assert error.value.code == "invalid_review_scope"
        with pytest.raises(WorkflowError):
            workflow.submit_payment(invoice_id)
        assert payment.submission_calls == 0


def test_flagged_screening_can_be_configured_as_reviewable_but_still_needs_a_human():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(
            tmp, _result(ScreeningStatus.FLAGGED), approval_token="tok", screening_positive_match_policy="review"
        )
        evaluated = workflow.evaluate(invoice_id)
        check = next(item for item in evaluated["decision"]["policy_checks"] if item["code"] == "screening_flagged")
        assert check["requires_human"] and check["overridable"]
        assert evaluated["decision"]["action"] == DecisionAction.ESCALATE.value
        approved = workflow.approve(
            invoice_id,
            {
                "reviewer": "ap",
                "approved": True,
                "note": "verified false positive",
                "acknowledged_checks": ["screening_flagged"],
            },
        )
        assert approved["decision"]["action"] == DecisionAction.PAY_NOW.value


def test_tightening_the_screening_policy_applies_to_invoices_evaluated_before_it():
    """The setting is not part of the evidence, so nothing re-evaluates these invoices by itself."""
    from arc_payables.attention import build_attention
    from arc_payables.cases import add_case_summaries, case_alert

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(
            tmp, _result(ScreeningStatus.FLAGGED), approval_token="tok", screening_positive_match_policy="review"
        )
        assert workflow.evaluate(invoice_id)["next_actions"][0]["action"] == "review"
        assert workflow.get_case(invoice_id)["items"][0]["fix"] == "human_review"

        settings.screening_positive_match_policy = "block"

        served = workflow.get_invoice(invoice_id)
        assert served["decision"]["reason"].startswith("Do not pay")
        check = next(item for item in served["decision"]["policy_checks"] if item["code"] == "screening_flagged")
        assert check["overridable"] is False
        (action,) = served["next_actions"]
        assert action["action"] == "resolve_blocking_evidence" and action["reason"].startswith("Do not pay")
        assert workflow.get_case(invoice_id)["items"][0]["fix"] == "source_record"
        alert = case_alert(store.case_row(invoice_id), workflow.case_items(invoice_id), "INV-1")
        assert "do not pay" in alert.summary
        listed = [
            row["case"]
            for item in add_case_summaries(workflow, build_attention(workflow))["items"]
            for row in (item.get("detail") or {}).get("invoices") or []
            if row["invoice_id"] == invoice_id
        ]
        assert listed and all(case["screening_matches"] == 1 and case["reviews"] == 0 for case in listed)

        with pytest.raises(WorkflowError) as error:
            workflow.approve(
                invoice_id,
                {"reviewer": "ap", "approved": True, "note": "n", "acknowledged_checks": ["screening_flagged"]},
            )
        assert error.value.code == "invalid_review_scope"
        # Acknowledging nothing, or only the other exceptions, releases nothing either.
        decision = store.get_decision(invoice_id)
        other = {"code": "missing_receipt", "passed": False, "detail": "", "requires_human": True, "overridable": True}
        for extra, acknowledged in (([], []), ([other], ["missing_receipt"])):
            changed = {**decision, "policy_checks": [*decision["policy_checks"], *extra]}
            store.save_evaluation(invoice_id, changed, "ESCALATED", store.get_evidence_snapshot(invoice_id))
            with pytest.raises(WorkflowError) as error:
                workflow.approve(
                    invoice_id, {"reviewer": "ap", "approved": True, "note": "n", "acknowledged_checks": acknowledged}
                )
            assert error.value.code == "blocked_by_evidence" and "screening_flagged" in str(error.value)
        assert not store.get_approval(invoice_id)

        # Rejecting it is still possible: that keeps the invoice held, which is what the match asks for.
        rejected = workflow.approve(
            invoice_id, {"reviewer": "ap", "approved": False, "note": "n", "acknowledged_checks": []}
        )
        assert rejected["state"] == "HELD"


def test_tightening_the_screening_policy_withdraws_a_match_already_approved():
    """The accepted match is stored as passed, so the payment stayed on offer until it was refused."""
    from arc_payables.attention import build_attention
    from arc_payables.cases import add_case_summaries

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(
            tmp, _result(ScreeningStatus.FLAGGED), approval_token="tok", screening_positive_match_policy="review"
        )
        workflow.evaluate(invoice_id)
        approval = {"reviewer": "ap", "approved": True, "note": "n", "acknowledged_checks": ["screening_flagged"]}
        assert workflow.approve(invoice_id, approval)["next_actions"][0]["action"] == "authorize_payment"

        settings.screening_positive_match_policy = "block"

        served = workflow.get_invoice(invoice_id)
        assert [check["code"] for check in served["decision"]["policy_checks"] if not check["passed"]] == [
            "screening_flagged"
        ]
        assert served["next_actions"][0]["reason"].startswith("Do not pay")
        assert served["decision"]["action"] == DecisionAction.ESCALATE.value
        assert served["decision"]["reason"].startswith("Do not pay")
        assert served["state"] == "ESCALATED"
        body = add_case_summaries(workflow, build_attention(workflow))
        waiting = next(item for item in body["items"] if item["code"] == "invoice_escalated")
        (row,) = waiting["detail"]["invoices"]
        assert row["invoice_id"] == invoice_id and row["case"]["screening_matches"] == 1
        assert store.get_decision(invoice_id)["action"] == DecisionAction.PAY_NOW.value, "reading writes nothing"
        with pytest.raises(WorkflowError):
            workflow.submit_payment(invoice_id)
        assert payment.submission_calls == 0


ACCEPT_MATCH = {"reviewer": "ap", "approved": True, "note": "n", "acknowledged_checks": ["screening_flagged"]}


def _reviewable_match(tmp):
    """An evaluated invoice whose supplier is flagged, where a reviewer may accept the match."""
    built = _workflow(
        tmp,
        _result(ScreeningStatus.FLAGGED),
        approval_token="tok",
        screening_positive_match_policy="review",
    )
    built[3].evaluate(built[4])
    return built


def _cases_pass(workflow, **options):
    """The cases step of one worker pass."""
    from arc_payables import worker

    report = worker.run_pass(workflow, rescreen=False, **options)
    return next(step for step in report.steps if step.name == "cases")


class _Sink:
    """A destination that accepts everything, so an alert counts as sent."""

    def send(self, alerts):
        return []


@pytest.mark.parametrize(
    "already", ["accepted", "accepted, then refused", "waiting for review", "waiting, then evaluated"]
)
def test_the_worker_says_not_to_pay_once_after_the_policy_is_tightened(already):
    """Whatever a reviewer had done by then, the last alert must not be one that asks for a review."""
    from arc_payables import worker

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        worker.run_pass(workflow, rescreen=False, alerts_sink=_Sink())
        assert not store.cases_awaiting_alert(), "the request for a review went out"
        if already.startswith("accepted"):
            workflow.approve(invoice_id, ACCEPT_MATCH)
            assert store.case_row(invoice_id)["status"] == "cleared"
        settings.screening_positive_match_policy = "block"
        if already.endswith("refused"):
            with pytest.raises(WorkflowError):
                workflow.submit_payment(invoice_id)
        if already.endswith("evaluated"):
            workflow.evaluate(invoice_id)

        reports = [worker.run_pass(workflow, rescreen=False, alerts_sink=_Sink()) for _ in range(2)]

        alerts = [[a["summary"] for a in r.alerts if a["code"] == "exception_case"] for r in reports]
        assert len(alerts[0]) == 1 and "do not pay" in alerts[0][0]
        assert alerts[1] == [], "told once"
        assert next(step for step in reports[1].steps if step.name == "cases").acted == 0
        assert store.case_row(invoice_id)["status"] == "open"
        assert store.get_state(invoice_id) == "ESCALATED"
        assert store.get_decision(invoice_id)["reason"].startswith("Do not pay")
        assert payment.submission_calls == 0


def test_a_withdrawn_match_is_evaluated_before_the_open_cases_use_up_the_pass():
    from dataclasses import replace

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, ACCEPT_MATCH)
        other = replace(store.get_invoice(invoice_id), id="older-case", invoice_number="OTHER-1")
        store.create_invoice(other, "older-case")
        workflow.evaluate("older-case")
        settings.screening_positive_match_policy = "block"
        workflow.evaluate("older-case")
        assert [row["invoice_id"] for row in store.open_case_rows()] == ["older-case"]

        _cases_pass(workflow, max_actions=1)

        assert store.case_row(invoice_id)["status"] == "open"


def test_an_outage_leaves_a_withdrawn_match_for_the_next_pass(monkeypatch):
    """Failing to read evidence must not make an invoice nobody paid look like an uncertain payment."""
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, ACCEPT_MATCH)
        settings.screening_positive_match_policy = "block"

        def down(*_args, **_kwargs):
            raise RuntimeError("accounting system unreachable")

        with monkeypatch.context() as patched:
            patched.setattr(workflow, "_load_context", down)
            assert _cases_pass(workflow).failed == 1
            assert store.get_state(invoice_id) == "ELIGIBLE"

        assert _cases_pass(workflow).acted == 1


def test_an_evaluation_that_keeps_failing_sends_no_alert_on_every_pass():
    from arc_payables import worker

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        worker.run_pass(workflow, rescreen=False, alerts_sink=_Sink())
        settings.screening_positive_match_policy = "block"

        class Broken:
            def recommend(self, _context):
                raise RuntimeError("planner down")

        real, workflow.agent = workflow.agent, Broken()
        for _ in range(2):
            report = worker.run_pass(workflow, rescreen=False, alerts_sink=_Sink())
            assert not [alert for alert in report.alerts if alert["code"] == "exception_case"]
            assert store.get_state(invoice_id) == "ESCALATED", "a failure is not an uncertain payment"

        workflow.agent = real
        report = worker.run_pass(workflow, rescreen=False, alerts_sink=_Sink())
        assert len([alert for alert in report.alerts if alert["code"] == "exception_case"]) == 1


def test_a_rejected_match_stays_rejected_when_the_policy_is_tightened():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, {**ACCEPT_MATCH, "approved": False, "acknowledged_checks": []})
        settings.screening_positive_match_policy = "block"

        _cases_pass(workflow)

        assert store.get_state(invoice_id) == "HELD"


def _authorize_without_sending(workflow, payment, invoice_id) -> int:
    """Authorize a payment whose submission fails before anything is broadcast. Returns the calls so far."""
    real = payment.submit_authorized

    def outage(*_args, **_kwargs):
        raise RuntimeError("nothing broadcast")

    payment.submit_authorized = outage
    workflow.submit_payment(invoice_id)
    payment.submit_authorized = real
    return payment.submission_calls


@pytest.mark.parametrize(
    ("now", "code"),
    [
        (ScreeningStatus.FLAGGED, "WITHHELD_SCREENING"),
        (ScreeningStatus.INCONCLUSIVE, "WITHHELD_SCREENING"),
        (ScreeningStatus.UNAVAILABLE, "WITHHELD_CHECK_UNAVAILABLE"),
    ],
)
def test_an_unsent_payment_is_withheld_when_its_supplier_no_longer_screens_clear(now, code):
    """Nothing evaluates an invoice while its payment is live, so the stored decision still says clear."""
    from arc_payables import worker

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(tmp, _result(ScreeningStatus.CLEAR))
        workflow.evaluate(invoice_id)
        sent = _authorize_without_sending(workflow, payment, invoice_id)

        workflow.screener = _StubScreener(_result(now))
        worker.run_pass(workflow, rescreen=False)
        assert payment.submission_calls == sent
        assert store.get_payment(invoice_id)["failure_code"] == code
        reason = workflow.get_invoice(invoice_id)["next_actions"][0]["reason"]
        assert "one sent earlier can still arrive" in reason, "a send that timed out may have gone through"
        assert ("no longer passes the screening" in reason) is (code == "WITHHELD_SCREENING"), (
            "an outage is not a match"
        )

        workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))
        workflow.submit_payment(invoice_id)
        assert payment.submission_calls == sent + 1, "withheld, not cancelled"


def test_an_unsent_payment_is_withheld_when_the_supplier_has_a_new_wallet():
    """The new wallet screens clear, but the authorization still pays the old one."""
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(tmp, _result(ScreeningStatus.CLEAR))
        workflow.evaluate(invoice_id)
        sent = _authorize_without_sending(workflow, payment, invoice_id)
        supplier_id = store.get_invoice(invoice_id).supplier_id
        supplier = store.get_supplier_fixture(supplier_id)
        store.seed_fixture("supplier", supplier_id, {**supplier, "approved_wallet": "0x" + "2" * 40})

        workflow.submit_payment(invoice_id)

        assert payment.submission_calls == sent
        assert store.get_payment(invoice_id)["failure_code"] == "WITHHELD_WALLET_CHANGED"


def test_a_changed_balance_does_not_void_an_accepted_screening_exception_before_a_resend():
    """A reserve waiver ties an approval to the exact balance, and a failed attempt can spend gas."""
    from dataclasses import replace

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(tmp, _result(ScreeningStatus.UNAVAILABLE))
        settings.min_reserve_usdc = Decimal("1000000")
        workflow.evaluate(invoice_id)
        accepted = {**ACCEPT_MATCH, "acknowledged_checks": ["cash_reserve", "screening_unavailable"]}
        workflow.approve(invoice_id, accepted)
        sent = _authorize_without_sending(workflow, payment, invoice_id)
        balance = payment.get_balance
        payment.get_balance = lambda: replace(balance(), balance_units=balance().balance_units - 1)

        workflow.submit_payment(invoice_id)

        assert payment.submission_calls == sent + 1


@pytest.mark.parametrize(
    ("screens", "settles"),
    [
        (ScreeningStatus.CLEAR, "during the check"),
        (ScreeningStatus.FLAGGED, "during the check"),
        (ScreeningStatus.FLAGGED, "just before the write"),
    ],
)
def test_a_payment_that_settles_while_a_resend_is_checked_keeps_its_result(screens, settles, monkeypatch):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(tmp, _result(ScreeningStatus.CLEAR))
        workflow.evaluate(invoice_id)
        sent = _authorize_without_sending(workflow, payment, invoice_id)
        workflow.screener = _StubScreener(_result(screens))

        def settle():
            store.update_payment(
                invoice_id,
                {"confirmation_status": "CONFIRMED", "transaction_hash": "0x" + "ab" * 32},
                "ERP_RECORDED",
                "TEST_SETTLED",
            )

        if settles == "during the check":
            real = workflow._load_context
            monkeypatch.setattr(workflow, "_load_context", lambda invoice: (settle(), real(invoice))[1])
        else:
            write = store.update_payment

            def late(*args, **kwargs):
                monkeypatch.setattr(store, "update_payment", write)
                settle()
                return write(*args, **kwargs)

            monkeypatch.setattr(store, "update_payment", late)
        workflow.submit_payment(invoice_id)

        assert store.get_payment(invoice_id)["confirmation_status"] == "CONFIRMED"
        assert store.get_state(invoice_id) == "ERP_RECORDED"
        assert payment.submission_calls == sent


@pytest.mark.parametrize("opened_for", ["another check, after the match was accepted", "an unclear result"])
def test_a_case_open_for_something_else_alerts_when_a_match_starts_to_block(opened_for):
    from arc_payables import worker

    def alerts():
        report = worker.run_pass(workflow, rescreen=False, alerts_sink=_Sink())
        return [alert["summary"] for alert in report.alerts if alert["code"] == "exception_case"]

    with TemporaryDirectory() as tmp:
        if opened_for == "an unclear result":
            settings, store, payment, workflow, invoice_id = _workflow(tmp, _result(ScreeningStatus.INCONCLUSIVE))
            workflow.evaluate(invoice_id)
        else:
            settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
            workflow.approve(invoice_id, ACCEPT_MATCH)
            settings.min_reserve_usdc = Decimal("1000000")
            workflow.evaluate(invoice_id)
        (first,) = alerts()
        assert "for a reviewer" in first

        settings.screening_positive_match_policy = "block"
        workflow.screener = _StubScreener(_result(ScreeningStatus.FLAGGED))

        (second,) = alerts()
        assert "do not pay" in second
        assert alerts() == []


class _Stopped(BaseException):
    """The process ends here. Nothing in the service may catch it."""


def _stop(*_args, **_kwargs):
    raise _Stopped


def _withheld(tmp):
    """An authorized, unsent payment whose supplier is now flagged, and that has been withheld for it."""
    built = _workflow(tmp, _result(ScreeningStatus.CLEAR))
    settings, store, payment, workflow, invoice_id = built
    workflow.evaluate(invoice_id)
    _authorize_without_sending(workflow, payment, invoice_id)
    workflow.screener = _StubScreener(_result(ScreeningStatus.FLAGGED))
    held = workflow.submit_payment(invoice_id)
    assert held["next_actions"][0]["reason"].startswith("Do not pay")
    return built


def _expire(settings, store, invoice_id) -> None:
    import time

    record = store.get_payment(invoice_id)
    expiry = int(time.time()) - settings.permit_expiry_margin_seconds - 1
    store.update_payment(invoice_id, {"permit": {**record["permit"], "expiry": expiry}}, record["state"], "TEST_SETUP")


def _pass_alerts(workflow) -> list[str]:
    from arc_payables import worker

    report = worker.run_pass(workflow, rescreen=False, alerts_sink=_Sink())
    return [alert["summary"] for alert in report.alerts if alert["code"] == "exception_case"]


def _raise_unreachable(_invoice):
    raise RuntimeError("accounting system unreachable")


@pytest.mark.parametrize("interrupted_by", ["nothing", "an outage", "a stop before the decision", "a stop after it"])
def test_a_withheld_payment_closes_at_once_and_still_alerts(interrupted_by, monkeypatch):
    """The expired permit must not hold up other payments, and the reason must reach a person regardless."""
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _withheld(tmp)
        sent = payment.submission_calls
        _expire(settings, store, invoice_id)
        with monkeypatch.context() as patched:
            if interrupted_by == "an outage":
                patched.setattr(workflow, "_load_context", _raise_unreachable)
                assert _pass_alerts(workflow) == []
            elif interrupted_by != "nothing":
                broken = "save_evaluation" if interrupted_by.endswith("decision") else "open_case"
                patched.setattr(store, broken, _stop)
                with pytest.raises(_Stopped):
                    workflow.submit_payment(invoice_id)
            else:
                workflow.submit_payment(invoice_id)
            closed = store.get_payment(invoice_id)
            assert (closed["state"], closed["failure_code"]) == ("FAILED", "WITHHELD_SCREENING")

        (alert,) = _pass_alerts(workflow)
        assert "do not pay" in alert
        assert _pass_alerts(workflow) == [], "told once"
        assert store.case_row(invoice_id)["status"] == "open"
        assert workflow.get_invoice(invoice_id)["decision"]["reason"].startswith("Do not pay")
        assert not store.get_payment(invoice_id)["needs_evaluation"]
        assert payment.submission_calls == sent


def test_an_uncertain_answer_just_before_closing_does_not_lose_the_evaluation():
    from arc_payables.domain import PaymentStatus, PaymentSubmission

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _withheld(tmp)
        inspect = payment.inspect_payment
        payment.inspect_payment = lambda _payment: PaymentSubmission(
            PaymentStatus.UNCERTAIN, failure_code="RECEIPT_NOT_OBSERVED"
        )
        answered = workflow.submit_payment(invoice_id)
        assert "uncertain" in answered["next_actions"][0]["reason"]
        payment.inspect_payment = inspect
        _expire(settings, store, invoice_id)

        (alert,) = _pass_alerts(workflow)

        assert "do not pay" in alert


def test_a_settlement_recorded_while_an_expired_payment_is_closed_is_kept():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _withheld(tmp)
        _expire(settings, store, invoice_id)
        inspect = payment.inspect_payment

        def settled_meanwhile(record):
            answer = inspect(record)
            store.update_payment(invoice_id, {"confirmation_status": "CONFIRMED"}, "ERP_RECORDED", "TEST_SETTLED")
            return answer

        payment.inspect_payment = settled_meanwhile
        workflow.submit_payment(invoice_id)

        assert store.get_payment(invoice_id)["confirmation_status"] == "CONFIRMED"
        assert store.get_state(invoice_id) == "ERP_RECORDED"


def test_a_check_that_ends_after_a_resend_began_does_not_call_it_unsent(monkeypatch):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _withheld(tmp)
        clear, down = _StubScreener(_result(ScreeningStatus.CLEAR)), _StubScreener(_result(ScreeningStatus.UNAVAILABLE))
        load = workflow._load_context

        def slow(invoice):
            # Another request screens the supplier clear, starts sending, and stops after the broadcast.
            monkeypatch.setattr(workflow, "_load_context", load)
            monkeypatch.setattr(payment, "submit_authorized", _stop)
            workflow.screener = clear
            with pytest.raises(_Stopped):
                workflow.submit_payment(invoice_id)
            workflow.screener = down
            return load(invoice)

        monkeypatch.setattr(workflow, "_load_context", slow)
        workflow.submit_payment(invoice_id)

        assert store.get_payment(invoice_id)["withheld_reason"] is None


def test_a_clear_result_does_not_overrule_a_payment_withheld_meanwhile(monkeypatch):
    """The payment was already uncertain, so withholding it changed neither its state nor its status."""
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(tmp, _result(ScreeningStatus.CLEAR))
        workflow.evaluate(invoice_id)
        sent = _authorize_without_sending(workflow, payment, invoice_id)
        load = workflow._load_context

        def slow(invoice):
            context = load(invoice)
            monkeypatch.setattr(workflow, "_load_context", load)
            workflow.screener = _StubScreener(_result(ScreeningStatus.FLAGGED))
            workflow.submit_payment(invoice_id)
            return context

        monkeypatch.setattr(workflow, "_load_context", slow)
        workflow.submit_payment(invoice_id)

        assert payment.submission_calls == sent
        assert store.get_payment(invoice_id)["withheld_reason"] == "WITHHELD_SCREENING"


@pytest.mark.parametrize(
    "change", ["paid by hand", "supplier on hold", "wallet no longer verified", "new wallet, not verified"]
)
def test_an_unsent_payment_is_withheld_when_the_accounting_record_no_longer_allows_it(change):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(tmp, _result(ScreeningStatus.CLEAR))
        workflow.evaluate(invoice_id)
        sent = _authorize_without_sending(workflow, payment, invoice_id)
        invoice = store.get_invoice(invoice_id)
        if change == "paid by hand":
            payable = store.get_fixture("erp_payable", invoice.purchase_invoice_id)
            store.seed_fixture("erp_payable", invoice.purchase_invoice_id, {**payable, "status": "PAID"})
        else:
            update = {
                "supplier on hold": {"payment_blocked": True},
                "wallet no longer verified": {"wallet_verified": False},
                "new wallet, not verified": {"wallet_verified": False, "approved_wallet": "0x" + "2" * 40},
            }[change]
            supplier = store.get_supplier_fixture(invoice.supplier_id)
            store.seed_fixture("supplier", invoice.supplier_id, {**supplier, **update})

        held = workflow.submit_payment(invoice_id)

        assert payment.submission_calls == sent
        assert held["payment"]["withheld_reason"] == "WITHHELD_CHECKS_FAILED"
        assert "Do not pay it another way" in held["next_actions"][0]["reason"]


def test_an_unsent_payment_still_goes_out_when_only_the_reserve_or_the_timing_changed():
    """Both were settled when it was authorized, with this payment's own amount counted."""
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(tmp, _result(ScreeningStatus.CLEAR))
        workflow.evaluate(invoice_id)
        sent = _authorize_without_sending(workflow, payment, invoice_id)
        settings.min_reserve_usdc = Decimal("1000000")

        workflow.submit_payment(invoice_id)

        assert payment.submission_calls == sent + 1


def test_a_rejection_stands_although_the_closed_payment_was_never_evaluated(monkeypatch):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, ACCEPT_MATCH)
        _authorize_without_sending(workflow, payment, invoice_id)
        settings.screening_positive_match_policy = "block"
        workflow.submit_payment(invoice_id)
        _expire(settings, store, invoice_id)
        with monkeypatch.context() as patched:
            patched.setattr(workflow, "_load_context", _raise_unreachable)
            workflow.submit_payment(invoice_id)
        assert store.failed_payments_to_evaluate() == [invoice_id]

        workflow.approve(invoice_id, {**ACCEPT_MATCH, "approved": False, "acknowledged_checks": []})
        _pass_alerts(workflow)

        assert store.get_state(invoice_id) == "HELD"


def test_an_accepted_match_on_an_invoice_that_is_not_due_yet_is_withdrawn_too():
    from dataclasses import replace
    from datetime import date, timedelta

    from arc_payables.attention import build_attention

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        invoice = store.get_invoice(invoice_id)
        due = date.today() + timedelta(days=60)
        store.update_invoice_record(replace(invoice, due_date=due), "TEST_NOT_DUE")
        workflow.evaluate(invoice_id)
        assert workflow.approve(invoice_id, ACCEPT_MATCH)["state"] == "WAITING"

        settings.screening_positive_match_policy = "block"

        served = workflow.get_invoice(invoice_id)
        assert (served["state"], served["decision"]["action"]) == ("ESCALATED", "ESCALATE")
        assert served["decision"]["reason"].startswith("Do not pay")
        assert "invoice_escalated" in [item["code"] for item in build_attention(workflow)["items"]]
        rejected = workflow.approve(invoice_id, {**ACCEPT_MATCH, "approved": False, "acknowledged_checks": []})
        assert rejected["state"] == "HELD"


def test_a_rejection_that_arrives_during_a_recheck_stands(monkeypatch):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, ACCEPT_MATCH)
        settings.screening_positive_match_policy = "block"
        load = workflow._load_context

        def rejected_meanwhile(invoice):
            monkeypatch.setattr(workflow, "_load_context", load)
            workflow.approve(invoice_id, {**ACCEPT_MATCH, "approved": False, "acknowledged_checks": []})
            return load(invoice)

        monkeypatch.setattr(workflow, "_load_context", rejected_meanwhile)
        for _ in range(2):
            _pass_alerts(workflow)

        assert store.get_state(invoice_id) == "HELD"


REJECTION = {**ACCEPT_MATCH, "approved": False, "acknowledged_checks": []}
REOPENING = {"reviewer": "R", "note": "Cleared with the supplier"}


@pytest.mark.parametrize("afterwards", ["supplier clears", "match stands", "policy relaxed"])
def test_a_rejected_invoice_is_not_paid_or_reopened_by_a_payment_request(afterwards):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, ACCEPT_MATCH)
        settings.screening_positive_match_policy = "block"
        workflow.approve(invoice_id, REJECTION)
        if afterwards == "supplier clears":
            workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))
        elif afterwards == "policy relaxed":
            settings.screening_positive_match_policy = "review"

        for _ in range(2):
            with pytest.raises(WorkflowError) as refused:
                workflow.submit_payment(invoice_id)
            assert refused.value.code == "rejected_by_reviewer"
            _pass_alerts(workflow)

        assert store.get_state(invoice_id) == "HELD"
        assert store.get_payment(invoice_id) is None
        assert store.get_decision(invoice_id)["action"] == "ESCALATE", "what the reviewer rejected"


def test_the_worker_leaves_a_rejected_invoice_alone_until_a_reviewer_reopens_it():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, REJECTION)
        workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))

        for _ in range(2):
            _pass_alerts(workflow)
        assert store.get_state(invoice_id) == "HELD"
        assert store.case_row(invoice_id)["status"] == "open"

        assert workflow.reopen(invoice_id, REOPENING)["state"] == "ELIGIBLE"
        workflow.submit_payment(invoice_id)
        assert payment.submission_calls == 1


def test_an_invoice_held_by_a_new_evaluation_is_no_longer_treated_as_rejected():
    """A decision to hold leaves the same state as a rejection, but the worker has to follow it up."""
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, REJECTION)
        workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))
        supplier_id = store.get_invoice(invoice_id).supplier_id
        supplier = store.get_supplier_fixture(supplier_id)
        store.seed_fixture("supplier", supplier_id, {**supplier, "payment_blocked": True})
        assert workflow.reopen(invoice_id, REOPENING)["state"] == "HELD"

        store.seed_fixture("supplier", supplier_id, supplier)
        _pass_alerts(workflow)

        assert store.get_state(invoice_id) == "ELIGIBLE"


def test_reopening_accepts_no_exception():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, REJECTION)

        reopened = workflow.reopen(invoice_id, REOPENING)

        assert (reopened["state"], reopened["rejected"]) == ("ESCALATED", False)
        with pytest.raises(WorkflowError):
            workflow.submit_payment(invoice_id)
        assert workflow.approve(invoice_id, REJECTION)["rejected"] is True, "it can be rejected again"
        with pytest.raises(WorkflowError) as refused:
            workflow.evaluate(invoice_id)
        assert refused.value.code == "rejected_by_reviewer"


def test_a_rejection_stands_when_the_evaluation_of_its_reopening_fails(monkeypatch):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, REJECTION)
        with monkeypatch.context() as patched:
            patched.setattr(workflow, "_load_context", _raise_unreachable)
            with pytest.raises(WorkflowError):
                workflow.reopen(invoice_id, REOPENING)
        workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))
        with pytest.raises(WorkflowError) as refused:
            workflow.evaluate(invoice_id)
        assert refused.value.code == "rejected_by_reviewer"

        assert workflow.reopen(invoice_id, REOPENING)["state"] == "ELIGIBLE"


def test_a_rejection_that_was_evaluated_away_before_reopening_existed_stays_ended():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, REJECTION)
        with store._connect() as connection:
            store._append_event(connection, invoice_id, "DECISION_RECORDED", "HELD", {})
            connection.commit()

        assert workflow.rejected(invoice_id) is False
        assert workflow.evaluate(invoice_id)["state"] == "ESCALATED"


def _withheld_then_rejected(tmp):
    built = _withheld(tmp)
    settings, store, payment, workflow, invoice_id = built
    settings.screening_positive_match_policy = "review"
    workflow.evaluate(invoice_id)
    assert store.get_decision(invoice_id)["action"] == "ESCALATE"
    workflow.approve(invoice_id, REJECTION)
    return built


def test_an_unsent_payment_does_not_go_out_after_its_invoice_was_rejected():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _withheld_then_rejected(tmp)
        sent = payment.submission_calls
        workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))

        workflow.submit_payment(invoice_id)
        _pass_alerts(workflow)

        assert payment.submission_calls == sent
        assert store.get_payment(invoice_id)["withheld_reason"] == "WITHHELD_REJECTED"


def test_a_rejection_that_lands_just_before_the_resend_stops_it(monkeypatch):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _withheld(tmp)
        settings.screening_positive_match_policy = "review"
        workflow.evaluate(invoice_id)
        workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))
        sent = payment.submission_calls
        update = store.update_payment

        def rejected_first(*args, **kwargs):
            monkeypatch.setattr(store, "update_payment", update)
            assert args[3] == "PERMIT_RESEND_STARTED"
            workflow.approve(invoice_id, REJECTION)
            return update(*args, **kwargs)

        monkeypatch.setattr(store, "update_payment", rejected_first)
        workflow.submit_payment(invoice_id)
        workflow.submit_payment(invoice_id)

        assert payment.submission_calls == sent
        assert store.get_payment(invoice_id)["withheld_reason"] == "WITHHELD_REJECTED"


def test_a_rejection_taken_back_before_the_payment_closes_still_gets_its_case():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _withheld_then_rejected(tmp)
        workflow.reopen(invoice_id, REOPENING)
        _expire(settings, store, invoice_id)

        assert len(_pass_alerts(workflow)) == 1
        assert store.get_payment(invoice_id)["state"] == "FAILED"
        assert store.case_row(invoice_id)["status"] == "open"


def test_a_rejected_invoice_is_not_planned_or_forecast_as_payable():
    from arc_payables.prioritisation import PaymentPrioritiser

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, REJECTION)
        workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))

        plan = PaymentPrioritiser(workflow).plan()
        assert invoice_id not in [entry.invoice_id for entry in plan.ordered]
        (entry,) = [entry for entry in plan.excluded if entry.invoice_id == invoice_id]
        assert "rejected_by_reviewer" in entry.reasons and "has to reopen it" in entry.reason

        workflow.reopen(invoice_id, REOPENING)
        assert invoice_id in [entry.invoice_id for entry in PaymentPrioritiser(workflow).plan().ordered]


def test_a_rejected_case_is_not_stamped_as_rechecked():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        assert workflow.get_case(invoice_id)["rejected"] is False
        assert workflow.approve(invoice_id, REJECTION)["rejected"] is True
        checked = store.case_row(invoice_id)["last_checked_at"]

        _pass_alerts(workflow)

        case = workflow.get_case(invoice_id)
        assert case["rejected"] is True and case["draft"] is None
        assert case["last_checked_at"] == checked


def test_rejected_cases_do_not_use_up_the_pass_before_other_open_cases():
    from dataclasses import replace

    from arc_payables import worker

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, rejected_id = _reviewable_match(tmp)
        workflow.approve(rejected_id, REJECTION)
        first = store.get_invoice(rejected_id)
        payable = store.get_fixture("erp_payable", first.purchase_invoice_id)
        store.seed_fixture("erp_payable", "PINV-OTHER", {**payable, "invoice_number": "OTHER-1"})
        other, _ = workflow.import_invoice("PINV-OTHER", "import-other")
        store.update_invoice_record(replace(other, supplier_id=first.supplier_id), "TEST_SETUP")
        workflow.evaluate(other.id)
        assert [row["invoice_id"] for row in store.open_case_rows()] == [rejected_id, other.id]
        before = store.case_row(other.id)["last_checked_at"]

        report = worker.run_pass(workflow, rescreen=False, max_actions=1)

        (step,) = [step for step in report.steps if step.name == "cases"]
        assert (step.examined, step.detail.get("deferred")) == (1, None)
        assert store.case_row(other.id)["last_checked_at"] != before


def test_an_unreachable_provider_does_not_end_do_not_pay():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _withheld(tmp)
        inspect = payment.inspect_payment
        payment.inspect_payment = _raise_unreachable

        during = workflow.submit_payment(invoice_id)

        assert during["payment"]["confirmation_status"] == "UNAVAILABLE"
        assert during["next_actions"][0]["reason"].startswith("Do not pay")
        payment.inspect_payment = inspect
        _expire(settings, store, invoice_id)
        assert workflow.submit_payment(invoice_id)["payment"]["failure_code"] == "WITHHELD_SCREENING"


@pytest.mark.parametrize("outage", ["screening", "accounting"])
def test_an_outage_during_a_later_check_does_not_end_do_not_pay(outage, monkeypatch):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _withheld(tmp)
        if outage == "screening":
            workflow.screener = _StubScreener(_result(ScreeningStatus.UNAVAILABLE))
        else:
            monkeypatch.setattr(workflow, "_load_context", _raise_unreachable)

        during = workflow.submit_payment(invoice_id)

        assert during["payment"]["withheld_reason"] == "WITHHELD_SCREENING"
        assert during["next_actions"][0]["reason"].startswith("Do not pay")


def test_a_rejected_invoice_with_a_live_payment_can_still_be_reconciled():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _withheld_then_rejected(tmp)

        served = workflow.get_invoice(invoice_id)

        assert served["rejected"] is True
        assert served["state"] == "NEEDS_RECONCILIATION"
        assert "Do not pay it another way" in served["next_actions"][0]["reason"]


def test_a_rejection_does_not_erase_a_match_recorded_while_it_was_made(monkeypatch):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(tmp, _result(ScreeningStatus.CLEAR))
        settings.min_reserve_usdc = Decimal("1000000")
        assert workflow.evaluate(invoice_id)["state"] == "ESCALATED"
        record = store.record_approval

        def flagged_meanwhile(*args, **kwargs):
            monkeypatch.setattr(store, "record_approval", record)
            workflow.screener = _StubScreener(_result(ScreeningStatus.FLAGGED))
            workflow.recheck_case(invoice_id)
            return record(*args, **kwargs)

        monkeypatch.setattr(store, "record_approval", flagged_meanwhile)
        rejected = workflow.approve(invoice_id, REJECTION)

        assert rejected["state"] == "HELD" and rejected["rejected"] is True
        assert rejected["decision"]["reason"].startswith("Do not pay")
        assert "screening_flagged" in [item["check_code"] for item in store.case_items(invoice_id)]
        assert len(store.get_approval(invoice_id)) == 1, "one rejection on record"


def test_intake_does_not_evaluate_a_rejection_away():
    """The invoice was relinked, so intake finds its old payable open and imports the same invoice again."""
    from dataclasses import replace

    from arc_payables import worker

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, first_id = _reviewable_match(tmp)
        first = store.get_invoice(first_id)
        payable = store.get_fixture("erp_payable", first.purchase_invoice_id)
        for name in ("PINV-A", "PINV-B"):
            store.seed_fixture("erp_payable", name, {**payable, "invoice_id": name, "invoice_number": name})
        worker.run_pass(workflow, rescreen=False, intake=True)
        (imported,) = [i for i, _state in store.list_invoices() if i.purchase_invoice_id == "PINV-A"]
        store.update_invoice_record(replace(imported, purchase_invoice_id="PINV-B"), "TEST_RELINKED")
        assert workflow.approve(imported.id, REJECTION)["rejected"] is True

        worker.run_pass(workflow, rescreen=False, intake=True)

        assert workflow.rejected(imported.id)
        assert store.get_state(imported.id) == "HELD"


def test_a_slow_recheck_does_not_replace_a_newer_decision(monkeypatch):
    """Both end escalated and nobody reviewed anything, so only the decision itself tells them apart."""
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        settings.min_reserve_usdc = Decimal("1000000")
        workflow.evaluate(invoice_id)
        settings.min_reserve_usdc = Decimal("2000000")
        settings.screening_positive_match_policy = "block"
        decide = workflow._decide_now

        def evaluated_meanwhile(invoice, context):
            stale = decide(invoice, context)
            monkeypatch.setattr(workflow, "_decide_now", decide)
            settings.min_reserve_usdc = Decimal("0")
            assert workflow.evaluate(invoice_id)["state"] == "ESCALATED"
            return stale

        monkeypatch.setattr(workflow, "_decide_now", evaluated_meanwhile)
        workflow.recheck_case(invoice_id)

        failing = [c["code"] for c in store.get_decision(invoice_id)["policy_checks"] if not c["passed"]]
        assert "cash_reserve" not in failing
        assert "cash_reserve" not in [item["check_code"] for item in store.case_items(invoice_id)]


def test_a_rejected_invoice_whose_payment_closed_takes_no_action_from_every_pass():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _withheld_then_rejected(tmp)
        workflow.submit_payment(invoice_id)
        _expire(settings, store, invoice_id)
        workflow.submit_payment(invoice_id)

        assert store.get_payment(invoice_id)["state"] == "FAILED"
        assert workflow.invoices_to_catch_up() == []
        with pytest.raises(WorkflowError):
            workflow.submit_payment(invoice_id)


@pytest.mark.parametrize("arrives", ["before the evaluation", "as it starts"])
def test_the_worker_never_evaluates_a_rejection_away(arrives, monkeypatch):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, ACCEPT_MATCH)
        settings.screening_positive_match_policy = "block"
        workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))
        if arrives == "as it starts":
            set_state = store.set_state

            def rejected_first(*args, **kwargs):
                monkeypatch.setattr(store, "set_state", set_state)
                workflow.approve(invoice_id, REJECTION)
                return set_state(*args, **kwargs)

            monkeypatch.setattr(store, "set_state", rejected_first)
        else:
            workflow.approve(invoice_id, REJECTION)

        workflow.evaluate(invoice_id, keep_rejection=True)

        assert store.get_state(invoice_id) == "HELD"
        with pytest.raises(WorkflowError):
            workflow.submit_payment(invoice_id)


def test_autopay_does_not_pay_an_invoice_rejected_while_it_planned(monkeypatch):
    from arc_payables import worker
    from arc_payables.prioritisation import PaymentPrioritiser

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, ACCEPT_MATCH)
        settings.screening_positive_match_policy = "block"
        workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))
        digest = PaymentPrioritiser.current_input_digest

        def rejected_meanwhile(self):
            answer = digest(self)
            if store.get_state(invoice_id) != "HELD":
                workflow.approve(invoice_id, REJECTION)
            return answer

        monkeypatch.setattr(PaymentPrioritiser, "current_input_digest", rejected_meanwhile)
        monkeypatch.setattr(workflow, "invoices_to_catch_up", lambda: [])
        settings.worker_autopay = True
        worker.run_pass(workflow, rescreen=False, autopay=True)

        assert store.get_approval(invoice_id)[-1]["approved"] is False, "the rejection happened during the pass"
        assert store.get_payment(invoice_id) is None
        assert store.get_state(invoice_id) == "HELD"


def test_an_approval_ends_a_rejection_even_when_the_evaluation_after_it_fails(monkeypatch):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, REJECTION)
        with monkeypatch.context() as patched:
            patched.setattr(workflow, "_load_context", _raise_unreachable)
            with pytest.raises(WorkflowError):
                workflow.approve(invoice_id, ACCEPT_MATCH)
        workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))

        _pass_alerts(workflow)

        assert store.get_state(invoice_id) == "ELIGIBLE"


def test_an_evaluation_that_fails_does_not_end_a_rejection(monkeypatch):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, REJECTION)
        with monkeypatch.context() as patched:
            patched.setattr(workflow, "_load_context", _raise_unreachable)
            with pytest.raises(WorkflowError) as refused:
                workflow.evaluate(invoice_id)
            assert refused.value.code == "rejected_by_reviewer"
        workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))

        _pass_alerts(workflow)

        assert store.get_decision(invoice_id)["action"] == "ESCALATE"
        with pytest.raises(WorkflowError):
            workflow.submit_payment(invoice_id)


@pytest.mark.parametrize("then_fails", [False, True])
@pytest.mark.parametrize("running", ["evaluate", "submit_payment"])
def test_a_rejection_that_arrives_during_an_evaluation_or_payment_check_stands(running, then_fails, monkeypatch):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, ACCEPT_MATCH)
        settings.screening_positive_match_policy = "block"
        load = workflow._load_context

        def rejected_meanwhile(invoice):
            monkeypatch.setattr(workflow, "_load_context", load)
            workflow.approve(invoice_id, REJECTION)
            workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))
            return _raise_unreachable(invoice) if then_fails else load(invoice)

        monkeypatch.setattr(workflow, "_load_context", rejected_meanwhile)
        if running == "evaluate" and not then_fails:
            workflow.evaluate(invoice_id)
        else:
            with pytest.raises(WorkflowError):
                getattr(workflow, running)(invoice_id)

        assert store.get_state(invoice_id) == "HELD"
        assert store.get_payment(invoice_id) is None


def test_the_do_not_pay_alert_is_not_dropped_as_a_repeat_of_an_earlier_one():
    from arc_payables import worker
    from arc_payables.alerting import WebhookSink

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(tmp, _result(ScreeningStatus.INCONCLUSIVE))
        posted: list[str] = []
        sink = WebhookSink(
            "https://alerts.example.test",
            poster=lambda _url, body: posted.extend(
                a["summary"] for a in body["alerts"] if "is on hold" in a["summary"]
            ),
        )
        workflow.evaluate(invoice_id)
        worker.run_pass(workflow, rescreen=False, alerts_sink=sink)
        assert len(posted) == 1 and "do not pay" not in posted[0]

        workflow.screener = _StubScreener(_result(ScreeningStatus.FLAGGED))
        for _ in range(2):
            worker.run_pass(workflow, rescreen=False, alerts_sink=sink)

        assert len(posted) == 2 and "do not pay" in posted[1]


@pytest.mark.parametrize("stopped_at", ["replace_case", "case lost before this version"])
def test_a_recorded_match_whose_case_was_never_updated_still_alerts(stopped_at, monkeypatch):
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        assert len(_pass_alerts(workflow)) == 1
        if stopped_at != "replace_case":
            workflow.approve(invoice_id, ACCEPT_MATCH)
        settings.screening_positive_match_policy = "block"
        with monkeypatch.context() as patched:
            patched.setattr(store, "replace_case", _stop)
            with pytest.raises(_Stopped):
                workflow.evaluate(invoice_id)

        (alert,) = _pass_alerts(workflow)

        assert "do not pay" in alert
        assert _pass_alerts(workflow) == []


def test_a_released_payment_is_no_longer_described_as_not_sent():
    """The process can stop after the broadcast, so the old reason must be gone before it."""
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(tmp, _result(ScreeningStatus.CLEAR))
        workflow.evaluate(invoice_id)
        _authorize_without_sending(workflow, payment, invoice_id)
        workflow.screener = _StubScreener(_result(ScreeningStatus.FLAGGED))
        workflow.submit_payment(invoice_id)
        workflow.screener = _StubScreener(_result(ScreeningStatus.CLEAR))

        payment.submit_authorized = _stop
        with pytest.raises(_Stopped):
            workflow.submit_payment(invoice_id)

        assert store.get_payment(invoice_id)["failure_code"] is None
        assert "uncertain" in workflow.get_invoice(invoice_id)["next_actions"][0]["reason"]


def test_a_withdrawn_match_can_be_rejected_before_anything_evaluates_it():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, ACCEPT_MATCH)
        settings.screening_positive_match_policy = "block"
        with pytest.raises(WorkflowError) as error:
            workflow.approve(invoice_id, {**ACCEPT_MATCH, "acknowledged_checks": []})
        assert error.value.code == "blocked_by_evidence"

        rejected = workflow.approve(invoice_id, {**ACCEPT_MATCH, "approved": False, "acknowledged_checks": []})

        assert rejected["state"] == "HELD"
        assert workflow.get_case(invoice_id)["status"] == "open"
        settings.screening_positive_match_policy = "review"
        with pytest.raises(WorkflowError):
            workflow.submit_payment(invoice_id)
        assert payment.submission_calls == 0


def test_a_case_open_for_another_check_lists_the_match_as_soon_as_it_counts_again():
    from arc_payables.cases import case_alert

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, ACCEPT_MATCH)
        assert workflow.get_case(invoice_id)["status"] == "cleared"
        settings.screening_positive_match_policy = "block"
        reopened = workflow.get_case(invoice_id)
        assert reopened["status"] == "open" and reopened["items"][0]["check_code"] == "screening_flagged"

        settings.screening_positive_match_policy = "review"
        settings.min_reserve_usdc = Decimal("1000000")
        workflow.evaluate(invoice_id)
        assert [item["check_code"] for item in workflow.get_case(invoice_id)["items"]] == ["cash_reserve"]
        settings.screening_positive_match_policy = "block"
        case = workflow.get_case(invoice_id)
        assert {item["check_code"] for item in case["items"]} == {"screening_flagged", "cash_reserve"}
        assert case["draft"] is None
        alert = case_alert(store.case_row(invoice_id), workflow.case_items(invoice_id), "INV-1")
        assert alert.summary.endswith("do not pay, the supplier matches a sanctions or risk list")


def test_accepting_one_match_does_not_release_an_unsent_payment_to_another():
    from dataclasses import replace

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _reviewable_match(tmp)
        workflow.approve(invoice_id, ACCEPT_MATCH)
        sent = _authorize_without_sending(workflow, payment, invoice_id)

        accepted = _result(ScreeningStatus.FLAGGED)
        other = replace(accepted, matches=(replace(accepted.matches[0], entity_id="NK-2"),))
        workflow.screener = _StubScreener(other)
        workflow.submit_payment(invoice_id)
        assert payment.submission_calls == sent

        workflow.screener = _StubScreener(accepted)
        workflow.submit_payment(invoice_id)
        assert payment.submission_calls == sent + 1


@pytest.mark.parametrize(("limit", "goes_out"), [("1000", True), ("900", False)])
def test_an_unclear_result_handled_by_a_limit_holds_an_unsent_payment_to_that_limit(limit, goes_out):
    """An unclear result allows a quarter of the full limit, and the invoice is 250 USDC."""
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(
            tmp,
            _result(ScreeningStatus.CLEAR),
            screening_medium_tier_handling="limit",
            max_invoice_usdc=limit,
        )
        workflow.evaluate(invoice_id)
        sent = _authorize_without_sending(workflow, payment, invoice_id)

        workflow.screener = _StubScreener(_result(ScreeningStatus.INCONCLUSIVE))
        workflow.submit_payment(invoice_id)

        assert (payment.submission_calls == sent + 1) is goes_out


def test_a_payment_authorized_but_not_sent_is_withheld_once_the_policy_is_tightened():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(
            tmp, _result(ScreeningStatus.FLAGGED), approval_token="tok", screening_positive_match_policy="review"
        )
        workflow.evaluate(invoice_id)
        approval = {"reviewer": "ap", "approved": True, "note": "n", "acknowledged_checks": ["screening_flagged"]}
        workflow.approve(invoice_id, approval)
        real = payment.submit_authorized

        def outage(*_args, **_kwargs):
            raise RuntimeError("nothing broadcast")

        payment.submit_authorized = outage
        workflow.submit_payment(invoice_id)
        payment.submit_authorized = real
        sent = payment.submission_calls

        settings.screening_positive_match_policy = "block"
        workflow.submit_payment(invoice_id)
        assert payment.submission_calls == sent
        held = store.get_payment(invoice_id)
        assert held["failure_code"] == "WITHHELD_SCREENING"
        assert held["state"] == "NEEDS_RECONCILIATION"

        settings.screening_positive_match_policy = "review"
        workflow.submit_payment(invoice_id)
        assert payment.submission_calls == sent + 1, "the same authorization goes out where it is allowed"


def test_a_payment_made_before_the_policy_was_tightened_keeps_its_recorded_decision():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(
            tmp, _result(ScreeningStatus.FLAGGED), approval_token="tok", screening_positive_match_policy="review"
        )
        workflow.evaluate(invoice_id)
        approval = {"reviewer": "ap", "approved": True, "note": "n", "acknowledged_checks": ["screening_flagged"]}
        workflow.approve(invoice_id, approval)
        workflow.submit_payment(invoice_id)

        settings.screening_positive_match_policy = "block"

        assert workflow.get_invoice(invoice_id)["decision"] == store.get_decision(invoice_id)


def test_a_stale_balance_does_not_refuse_an_approval():
    """The evaluation that follows every approval reads a fresh balance, so it clears by itself."""
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(tmp, _result(ScreeningStatus.UNAVAILABLE))
        workflow.evaluate(invoice_id)
        decision = store.get_decision(invoice_id)
        checks = [
            {**check, "passed": False, "overridable": False} if check["code"] == "treasury_fresh" else check
            for check in decision["policy_checks"]
        ]
        assert checks != decision["policy_checks"]
        store.save_evaluation(
            invoice_id, {**decision, "policy_checks": checks}, "ESCALATED", store.get_evidence_snapshot(invoice_id)
        )

        approval = {"reviewer": "ap", "approved": True, "note": "n", "acknowledged_checks": ["screening_unavailable"]}
        assert workflow.approve(invoice_id, approval)["decision"]["action"] == DecisionAction.PAY_NOW.value


def test_ambiguous_and_unavailable_screening_require_review():
    for status in (ScreeningStatus.INCONCLUSIVE, ScreeningStatus.UNAVAILABLE):
        with TemporaryDirectory() as tmp:
            settings, store, payment, workflow, invoice_id = _workflow(tmp, _result(status))
            evaluated = workflow.evaluate(invoice_id)
            assert evaluated["decision"]["action"] == DecisionAction.ESCALATE.value
            expected_code = "screening_ambiguous" if status == ScreeningStatus.INCONCLUSIVE else "screening_unavailable"
            check = next(item for item in evaluated["decision"]["policy_checks"] if item["code"] == expected_code)
            assert check["requires_human"] and check["overridable"]
            with pytest.raises(WorkflowError):
                workflow.submit_payment(invoice_id)

            # And the acknowledgement for exactly that code must be honoured. An ambiguous result
            # was reported as reviewable while being absent from the acknowledgement vocabulary, so
            # the approval gate rejected the only name a reviewer could have used.
            approved = workflow.approve(
                invoice_id,
                {
                    "reviewer": "ap",
                    "approved": True,
                    "note": "screening checked out of band",
                    "acknowledged_checks": [expected_code],
                },
            )
            assert approved["decision"]["action"] == DecisionAction.PAY_NOW.value
            assert payment.submission_calls == 0


def test_screening_result_is_recorded_as_evidence_and_binds_the_hash():
    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(
            tmp, _result(ScreeningStatus.CLEAR, "clear per stub")
        )
        first = workflow.evaluate(invoice_id)
        assert first["decision"]["evidence_hash"]
        snapshot = store.get_evidence_snapshot(invoice_id)
        assert snapshot["screening"]["provider"] == "stub"
        assert snapshot["screening"]["status"] == "CLEAR"
        assert snapshot["screening"]["reason"] == "clear per stub"

    with TemporaryDirectory() as tmp:
        settings, store, payment, workflow, invoice_id = _workflow(
            tmp, _result(ScreeningStatus.INCONCLUSIVE, "possible match")
        )
        second = workflow.evaluate(invoice_id)
        assert second["decision"]["evidence_hash"] != first["decision"]["evidence_hash"]


def test_screening_provider_exception_fails_closed():
    class BrokenScreener:
        name = "broken"

        def screen(self, supplier, wallet):
            raise RuntimeError("provider exploded")

    with TemporaryDirectory() as tmp:
        settings = Settings(_env_file=None, database_path=Path(tmp) / "b.sqlite3")
        store = SQLiteEvidenceStore(settings.database_path)
        store.initialize()
        legitimate_id, _ = seed_demo(store)
        accounting = MockAccountingConnector(store)
        payment = MockPaymentProvider(store)
        workflow = APWorkflow(
            store,
            accounting,
            payment,
            payment.signer,
            DeterministicPolicy(settings, USDCOnlyConverter("USD")),
            settings,
            screener=BrokenScreener(),
        )
        evaluated = workflow.evaluate(legitimate_id)
        assert evaluated["decision"]["action"] == DecisionAction.ESCALATE.value
        check = next(item for item in evaluated["decision"]["policy_checks"] if item["code"] == "screening_unavailable")
        assert "raised an error" in check["detail"]
