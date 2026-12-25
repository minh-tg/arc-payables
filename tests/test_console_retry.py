"""The invoice page offers a retry once a payment has failed.

The actions were hidden whenever any payment existed, so a failed payment left the operator with no
button: the retry worked only through the API. A live payment still hides them.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
WEB = Path(__file__).resolve().parents[1] / "src" / "arc_payables" / "web"


def _actions_harness(cases: str) -> str:
    source = (WEB / "invoice.js").read_text()
    match = re.search(r"export function invoiceActions\(.*?\n\}\n", source, re.S)
    assert match, "invoiceActions not found"
    return "import assert from 'node:assert/strict';\n" + match.group().replace("export ", "", 1) + cases


def _run(tmp_path: Path, source: str) -> None:
    path = tmp_path / "actions.mjs"
    path.write_text(source)
    result = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


PAY_NOW = "{action: 'PAY_NOW', policy_checks: [{code: 'amount_limit', passed: true}]}"
ESCALATED = "{action: 'ESCALATE', policy_checks: [{code: 'amount_limit', passed: false, overridable: true, requires_human: true}]}"


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_a_failed_payment_offers_evaluate_approve_and_pay_again(tmp_path):
    _run(
        tmp_path,
        _actions_harness(f"""
const failed = {{state: 'FAILED', confirmation_status: 'FAILED'}};
let a = invoiceActions({{state: 'ELIGIBLE', decision: {PAY_NOW}, payment: failed}});
assert.equal(a.evaluate, true); assert.equal(a.pay, true); assert.equal(a.reconcile, false);
a = invoiceActions({{state: 'ESCALATED', decision: {ESCALATED}, payment: failed}});
assert.equal(a.approve, true);
a = invoiceActions({{state: 'NEEDS_RECONCILIATION', decision: {PAY_NOW}, payment: failed}});
assert.equal(a.reconcile, false); assert.equal(a.evaluate, true);
"""),
    )


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_a_live_payment_still_hides_them(tmp_path):
    _run(
        tmp_path,
        _actions_harness(f"""
const live = {{state: 'NEEDS_RECONCILIATION', confirmation_status: 'UNCERTAIN'}};
const a = invoiceActions({{state: 'NEEDS_RECONCILIATION', decision: {PAY_NOW}, payment: live}});
assert.equal(a.evaluate, false); assert.equal(a.pay, false); assert.equal(a.approve, false);
assert.equal(a.reconcile, true);
"""),
    )


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_a_payment_to_book_by_hand_has_no_button_and_says_what_to_do(tmp_path):
    text = re.search(r"export function nextActionText\(.*?\n\}\n", (WEB / "invoice.js").read_text(), re.S)
    assert text, "nextActionText not found"
    _run(
        tmp_path,
        _actions_harness(
            text.group().replace("export ", "", 1)
            + f"""
const detail = {{state: 'ERP_PENDING', decision: {PAY_NOW}, payment: {{state: 'ERP_PENDING', confirmation_status: 'CONFIRMED'}}}};
assert.equal(invoiceActions(detail).writeback, true);
detail.next_actions = [{{action: 'book_by_hand', reason: 'Book it by hand.'}}];
const a = invoiceActions(detail);
assert.equal(a.writeback, false); assert.equal(a.pay, false); assert.equal(a.evaluate, false);
assert.equal(nextActionText(detail, a, false, 'on'), 'Book it by hand.');
"""
        ),
    )
