"""A supplier the accounting system has blocked cannot be paid.

This is the one control where the interesting assertion is that nothing can talk past it: not the
policy's own overrides, and not a human approval. A finance team that puts a supplier on hold has
already made the decision, so this system reads it as evidence rather than treating it as an
exception to be cleared.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from arc_payables.audit_log import payment_report
from arc_payables.domain import WorkflowState
from arc_payables.frappe_adapter import FrappeAccountingConnector
from arc_payables.policy import reviewable_checks
from arc_payables.service import WorkflowError
from arc_payables.settings import Settings

SUPPLIER = "SUP-ACME-001"


def _block_supplier(store, *, reason: str = "the supplier is on hold", blocked: bool = True) -> None:
    fixture = store.get_supplier_fixture(SUPPLIER)
    store.seed_fixture("supplier", SUPPLIER, {**fixture, "payment_blocked": blocked, "blocked_reason": reason})


def test_a_blocked_supplier_holds_the_payment(runtime):
    _block_supplier(runtime["store"])
    result = runtime["workflow"].evaluate(runtime["legitimate_id"])

    assert result["state"] == WorkflowState.HELD.value
    check = next(item for item in result["decision"]["policy_checks"] if item["code"] == "supplier_blocked")
    assert check["passed"] is False
    assert "the supplier is on hold" in check["detail"]
    # The evidence reference points at the record the claim came from.
    assert any(ref["source"] == "trusted_supplier_record" for ref in result["decision"]["evidence"])


def test_a_blocked_supplier_cannot_reach_the_review_path(runtime):
    """Held is not Escalated, so there is no approval form to fill in for it.

    A blocked supplier is not an exception to acknowledge. Review exists for decisions a human
    should weigh, and this is not one of them: the answer is to change the record in the accounting
    system, not to approve past it.
    """
    _block_supplier(runtime["store"])
    runtime["workflow"].evaluate(runtime["legitimate_id"])
    detail = runtime["workflow"].get_invoice(runtime["legitimate_id"])

    check = next(item for item in detail["decision"]["policy_checks"] if item["code"] == "supplier_blocked")
    assert check["requires_human"] is False and check["overridable"] is False
    assert detail["state"] == WorkflowState.HELD.value

    with pytest.raises(WorkflowError) as refused:
        runtime["workflow"].approve(
            runtime["legitimate_id"],
            {
                "reviewer": "ap",
                "approved": True,
                "note": "trying to clear a blocked supplier",
                "acknowledged_checks": ["supplier_blocked"],
            },
        )
    assert refused.value.code == "not_escalated"

    # And the payment path is closed too.
    with pytest.raises(WorkflowError):
        runtime["workflow"].submit_payment(runtime["legitimate_id"])


def test_a_disabled_supplier_is_blocked_too(runtime):
    _block_supplier(runtime["store"], reason="the supplier record is disabled")
    result = runtime["workflow"].evaluate(runtime["legitimate_id"])
    assert result["state"] == WorkflowState.HELD.value
    check = next(item for item in result["decision"]["policy_checks"] if item["code"] == "supplier_blocked")
    assert "disabled" in check["detail"]


def test_the_advisory_layer_agrees_with_the_policy(runtime):
    """A disagreement here is what silently vetoed the reduced-limit path once already."""
    _block_supplier(runtime["store"])
    decision = runtime["workflow"].evaluate(runtime["legitimate_id"])["decision"]

    assert decision["advisory"]["decided_by"] == "heuristics"
    assert any("hold or disabled" in claim for claim in decision["advisory"]["material_claims"])
    assert "supplier_blocked" in decision["advisory"]["observation_codes"]
    assert decision["action"] == "HOLD"


def test_an_unblocked_supplier_is_unaffected(runtime):
    result = runtime["workflow"].evaluate(runtime["legitimate_id"])
    assert result["state"] == WorkflowState.ELIGIBLE.value
    assert all(item["code"] != "supplier_blocked" for item in result["decision"]["policy_checks"])


def test_the_connector_reads_hold_and_disabled_from_the_supplier_record(monkeypatch):
    connector = FrappeAccountingConnector(
        Settings(_env_file=None, frappe_url="http://erp.invalid", frappe_api_key="k", frappe_api_secret="s")
    )

    def supplier_doc(**fields):
        base = {
            "name": "SUP-1",
            "supplier_name": "Supplier One",
            "modified": "2026-01-01 00:00:00",
            "custom_usdc_wallet_address": "0x1111111111111111111111111111111111111111",
            "custom_usdc_wallet_verified": 1,
        }
        return {**base, **fields}

    for fields, blocked, fragment in (
        ({}, False, None),
        ({"on_hold": 1}, True, "on hold"),
        ({"disabled": 1}, True, "disabled"),
        ({"on_hold": 1, "disabled": 1}, True, "on hold"),
    ):
        monkeypatch.setattr(connector, "get_document", lambda doctype, name, fields=fields: supplier_doc(**fields))
        record = connector._supplier("SUP-1")
        assert record.payment_blocked is blocked, fields
        if fragment:
            assert fragment in (record.blocked_reason or ""), fields

    # A string "0" and a missing field both mean "not blocked".
    monkeypatch.setattr(connector, "get_document", lambda doctype, name: supplier_doc(on_hold="0", disabled=0))
    assert connector._supplier("SUP-1").payment_blocked is False


def test_a_decision_stored_as_reviewable_before_the_upgrade_offers_no_review(runtime):
    """An older version stored the missing supplier record as something a reviewer may accept."""
    from arc_payables import cases

    store, invoice_id = runtime["store"], runtime["legitimate_id"]
    runtime["workflow"].settings.max_invoice_usdc = Decimal("1")
    evaluated = runtime["workflow"].evaluate(invoice_id)
    decision = store.get_decision(invoice_id)
    decision["policy_checks"].append(
        {"code": "supplier_record", "passed": False, "detail": "", "requires_human": True, "overridable": True}
    )
    store.save_evaluation(invoice_id, decision, evaluated["state"], store.get_evidence_snapshot(invoice_id))
    old_item = {**store.case_items(invoice_id)[0], "check_code": "supplier_record", "fix": cases.HUMAN_REVIEW}
    items = cases.current_items([old_item], reviewable_checks(runtime["workflow"].settings))

    served = runtime["workflow"].get_invoice(invoice_id)
    flags = {check["code"]: check["overridable"] for check in served["decision"]["policy_checks"]}

    assert flags["supplier_record"] is False and flags["amount_limit"] is True
    assert served["next_actions"][0]["action"] == "resolve_blocking_evidence"
    # The audit report shows what was recorded, unchanged.
    assert payment_report(runtime["workflow"], invoice_id)["decision"] == store.get_decision(invoice_id)
    payload = cases.case_payload(store.case_row(invoice_id), items, [])
    assert payload["items"][0]["fix"] == cases.SOURCE_RECORD
    assert cases.case_summary(store.case_row(invoice_id), items)["reviews"] == 0


@pytest.mark.parametrize("problem", ["unlinked", "cancelled"])
def test_a_flagged_supplier_outranks_whatever_else_holds_the_invoice(runtime, problem):
    """Linking or correcting the invoice is not the next step while its supplier is flagged."""
    store, invoice_id = runtime["store"], runtime["legitimate_id"]
    invoice = store.get_invoice(invoice_id)
    wallet = store.get_supplier_fixture(SUPPLIER)["approved_wallet"]
    store.seed_fixture("screening", wallet.lower(), {"status": "FLAGGED"})
    if problem == "unlinked":
        store.update_invoice_record(replace(invoice, purchase_invoice_id=None), "TEST_UNLINKED")
    else:
        payable = store.get_fixture("erp_payable", invoice.purchase_invoice_id)
        store.seed_fixture("erp_payable", invoice.purchase_invoice_id, {**payable, "status": "CANCELLED"})

    result = runtime["workflow"].evaluate(invoice_id)

    assert result["decision"]["action"] == "HOLD"
    assert result["decision"]["reason"].startswith("Do not pay")
    (action,) = result["next_actions"]
    assert action["action"] == "resolve_blocking_evidence" and action["reason"].startswith("Do not pay")


def test_a_rejected_invoice_is_not_told_that_approval_cannot_help(runtime):
    """A rejection also holds the invoice, and a later approval does release that hold."""
    from arc_payables.attention import build_attention
    from arc_payables.explain import ATTENTION, STATES

    workflow, invoice_id = runtime["workflow"], runtime["legitimate_id"]
    workflow.settings.max_invoice_usdc = Decimal("1")
    workflow.evaluate(invoice_id)
    rejected = workflow.approve(
        invoice_id, {"reviewer": "ap", "approved": False, "note": "not yet", "acknowledged_checks": []}
    )
    assert rejected["state"] == WorkflowState.HELD.value
    assert rejected["next_actions"][0]["action"] == "review"

    held = next(item for item in build_attention(workflow)["items"] if item["code"] == "invoice_held")
    said = [held["summary"], STATES["HELD"]["action"], ATTENTION["invoice_held"]["action"]]
    assert not [text for text in said if "approval" in text.lower()]
