"""The exception case surface: a card on the invoice and a count on the attention queue.

The card carries API text, so it has to render that text as text, use only classes the stylesheet
defines, and stay read-only. These run the card and the queue cell through Node against a recorded
DOM, which is where a wrong helper or an extra class would otherwise reach a browser unnoticed.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
WEB = Path(__file__).resolve().parents[1] / "src" / "arc_payables" / "web"

PRELUDE = """
import assert from 'node:assert/strict';
function h(tag, attrs = {}, ...children) {
  const node = { tag, attrs, children: children.flat().filter((child) => child !== null && child !== undefined && child !== false) };
  node.classList = { add(...names) { node.attrs.class = [node.attrs.class, ...names].filter(Boolean).join(' '); } };
  return node;
}
function panel(title, ...content) { return h('section', { class: 'card' }, h('h2', {}, title), ...content); }
function table(headers, rows) { return h('div', { class: 'table-wrapper responsive-table' }, h('table', {}, rows)); }
function collapsible(title, ...content) { return h('details', { class: 'card' }, h('summary', {}, h('h2', {}, title)), ...content); }
function badge(text, kind) { return h('span', { class: 'badge' }, text); }
function formatTimestamp(value) { return String(value); }
function explainAction(kind, code) { return code === 'receipt_match' ? 'If it fails: record the missing receipt.' : ''; }
function collect(node, tags = [], texts = []) {
  if (typeof node === 'string') { texts.push(node); return { tags, texts }; }
  if (!node || !node.tag) return { tags, texts };
  tags.push(node.tag);
  for (const value of Object.values(node.attrs || {})) {
    assert.ok(!String(value).includes('<img'), `API text became an attribute: ${value}`);
  }
  (node.children || []).forEach((child) => collect(child, tags, texts));
  return { tags, texts };
}
"""


def _function(source: str, name: str) -> str:
    match = re.search(rf"function {name}\(.*?\n\}}\n", source, re.S)
    assert match, f"could not find {name} in the console source"
    return match.group()


def _run(tmp_path: Path, source: str) -> None:
    path = tmp_path / "console_case.mjs"
    path.write_text(source)
    result = subprocess.run([NODE, str(path)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


CASE_FUNCTIONS = ("caseRecord", "caseCard", "fixItem", "draftCard")

HOSTILE = '<img src=x onerror="alert(1)">'


def _case_card_harness(extra: str) -> str:
    source = (WEB / "invoice.js").read_text()
    app_source = (WEB / "app.js").read_text()
    helpers = "".join(_function(source, name) for name in CASE_FUNCTIONS)
    humanizer = "const HUMAN_TERMS = {};\n" + _function(app_source, "humanizeCode")
    return PRELUDE + humanizer + helpers + extra


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_humanize_code_preserves_sentences_and_humanizes_codes(tmp_path):
    _run(
        tmp_path,
        _case_card_harness(
            "assert.equal(humanizeCode('Draft, not sent'), 'Draft, not sent');"
            "assert.equal(humanizeCode('CHECKS_NOW_PASS'), 'Checks now pass');"
        ),
    )


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_the_case_card_renders_api_text_as_text_and_stays_read_only(tmp_path):
    _run(
        tmp_path,
        _case_card_harness(f"""
const card = caseCard({{
  invoice_id: 'inv-1', status: 'open', last_checked_at: null,
  items: [{{check_code: 'receipt_match', detail: '{HOSTILE}', fix: 'source_record',
           source_type: 'Purchase Receipt', source_id: '{HOSTILE}', owner_role: 'Receiving'}}],
  events: [{{type: '{HOSTILE}', at: '2026-10-15T09:00:00+00:00', detail: '{HOSTILE}'}}],
}});
const {{ tags, texts }} = collect(card);
assert.equal(card.tag, 'section');
assert.equal(card.attrs.class, 'card');
assert.ok(texts.includes('{HOSTILE}'), 'case detail stays a text child');
assert.ok(tags.includes('details') && tags.includes('summary'), 'the history is a native disclosure');
assert.ok(!tags.includes('button') && !tags.includes('a') && !tags.includes('input'), 'nothing on the card is an action');
"""),
    )


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_a_sanctions_match_is_never_described_as_a_record_to_correct(tmp_path):
    _run(
        tmp_path,
        _case_card_harness("""
const flagged = (fix) => collect(caseCard({
  invoice_id: 'inv-1', status: 'open', last_checked_at: null, events: [],
  items: [{check_code: 'screening_flagged', detail: 'Listed', fix, source_type: 'Screening result', source_id: null, owner_role: 'Compliance'}],
}, fix !== 'human_review')).texts.join(' ');
assert.ok(flagged('source_record').includes('Do not pay.'));
assert.ok(!/fix these/i.test(flagged('source_record')));
assert.ok(!flagged('source_record').includes('Create or link one'));
assert.ok(!flagged('human_review').includes('Do not pay.'), 'a deployment may let a reviewer decide');
const both = collect(caseCard({
  invoice_id: 'inv-1', status: 'open', last_checked_at: null, events: [],
  items: [{check_code: 'receipt_match', detail: 'Short', fix: 'source_record', source_type: 'Purchase Receipt', source_id: 'PR-1', owner_role: 'Receiving'},
          {check_code: 'screening_flagged', detail: 'Listed', fix: 'source_record', source_type: 'Screening result', source_id: null, owner_role: 'Compliance'}],
}, true)).texts.join(' ');
assert.ok(both.includes('Wait for the screening match'));
assert.ok(!both.includes('record the missing receipt') && !both.includes('PR-1'), 'no other row asks for action');
"""),
    )


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_a_record_to_correct_is_listed_once_and_named_in_the_box_above(tmp_path):
    _run(
        tmp_path,
        _case_card_harness(f"""
const items = [
  {{check_code: 'accounting_match', detail: '{HOSTILE}', fix: 'source_record', source_type: 'Purchase Invoice', source_id: 'PINV-1', owner_role: 'Accounts payable'}},
  {{check_code: 'amount_limit', detail: 'Too much', fix: 'human_review', source_type: 'Invoice', source_id: 'inv-1', owner_role: 'Treasury'}},
];
const card = (fixesAbove) => collect(caseCard({{invoice_id: 'inv-1', status: 'open', last_checked_at: null, events: [], items}}, true, true, false, fixesAbove)).texts.join(' ');
assert.ok(card(true).includes('Too much') && !card(true).includes('PINV-1'), 'the box already lists the record');
assert.ok(card(false).includes('Too much') && card(false).includes('PINV-1'), 'without the box the card lists both');
const box = collect(fixItem(items[0]));
assert.ok(box.texts.includes('{HOSTILE}') && box.texts.includes('PINV-1'));
assert.ok(box.texts.join(' ').includes('usually Accounts payable'));
"""),
    )


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_a_rejected_case_does_not_promise_a_recheck(tmp_path):
    _run(
        tmp_path,
        _case_card_harness("""
const words = (rejected) => collect(caseCard({
  invoice_id: 'inv-1', status: 'open', rejected, last_checked_at: null, events: [],
  items: [{check_code: 'receipt_match', detail: 'Short', fix: 'source_record', source_type: 'Purchase Receipt', source_id: 'PR-1', owner_role: 'Receiving'}],
}, true)).texts.join(' ');
assert.ok(words(false).includes('checked again on the next automatic run'));
assert.ok(!words(true).includes('next automatic run') && !words(true).includes('Not checked again yet'));
assert.ok(words(true).includes('a reviewer has to reopen it'));
"""),
    )


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_a_rejected_invoice_offers_approval_only_where_the_form_is_shown(tmp_path):
    source = (WEB / "invoice.js").read_text()
    _run(
        tmp_path,
        PRELUDE
        + _function(source, "reviewProgress")
        + _function(source, "nextActionText")
        + """
const text = (approve, approval) => nextActionText(
  { state: 'HELD', rejected: true, payment: null, decision: { reason: 'x' } }, { blocking: approve ? [] : [{ code: 'receipt_match' }], approve }, false, approval);
assert.ok(text(true, 'token').endsWith('has to reopen it first or approve it.'));
assert.ok(text(false, 'token').endsWith('has to reopen it first.'));
assert.ok(text(true, 'off').endsWith('has to reopen it first.'));
""",
    )


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior tests")
def test_a_cleared_case_is_neutral_and_claims_nothing_about_approval_or_payment(tmp_path):
    _run(
        tmp_path,
        _case_card_harness("""
const card = caseCard({invoice_id: 'inv-1', status: 'cleared', last_checked_at: '2026-10-15T09:30:00+00:00', items: [], events: []});
const { texts } = collect(card);
assert.equal(card.attrs.class, 'card');
assert.ok(texts.includes('Solved'));
assert.ok(texts.includes('The last check found no problems.'));
assert.ok(!/approved|paid/.test(texts.join(' ')), 'the case does not know, and stays there after the payment');
assert.ok(texts.some((text) => String(text).startsWith('Checked again ')));
"""),
    )


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_an_unknown_status_is_humanized_without_a_claim(tmp_path):
    _run(
        tmp_path,
        _case_card_harness("""
const card = caseCard({invoice_id: 'inv-1', status: 'reopened', last_checked_at: null, items: [], events: []});
const { texts } = collect(card);
assert.ok(texts.includes('Reopened'));
assert.equal(card.attrs.class, 'card');
assert.ok(!texts.some((text) => String(text).includes('not approved')), 'an unknown status adds no claim');
"""),
    )


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_the_to_fix_cell_counts_records_and_reviews(tmp_path):
    source = (WEB / "attention.js").read_text()
    _run(
        tmp_path,
        PRELUDE
        + _function(source, "caseCell")
        + """
assert.equal(caseCell({case: {status: 'open', source_fixes: 2, reviews: 1}}).children[0], '2 to fix, 1 for a reviewer');
assert.equal(caseCell({case: {status: 'open', source_fixes: 1, reviews: 0}}).children[0], '1 to fix');
assert.equal(caseCell({case: {status: 'open', source_fixes: 0, reviews: 1}}).children[0], '1 for a reviewer');
assert.equal(caseCell({}), '—');
assert.equal(caseCell({case: {status: 'open', source_fixes: 0, reviews: 1, screening_matches: 1}}).children[0], 'Do not pay: screening match');
const cleared = caseCell({case: {status: 'cleared', source_fixes: 0, reviews: 0}});
assert.equal(cleared.children[0], '—');
assert.equal(cleared.children[1], ' ');
assert.equal(cleared.children[2].children[0], 'Solved');
""",
    )


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_the_draft_card_labels_an_unsent_model_note_and_renders_text_as_text(tmp_path):
    _run(
        tmp_path,
        _case_card_harness(f"""
const card = draftCard({{text: '{HOSTILE}', source: 'model', check_code: 'receipt_match', owner_role: 'Receiving', created_at: '2026-10-15T09:00:00+00:00'}});
const {{ tags, texts }} = collect(card);
assert.equal(card.tag, 'details');
assert.ok(texts.includes('{HOSTILE}'), 'draft text stays a text child');
assert.ok(texts.includes('Not sent'), 'the badge states the draft is unsent');
assert.ok(texts.some((text) => String(text).includes('language model')), 'a model draft says so');
assert.ok(texts.some((text) => String(text).includes('not sent from here')), 'the notice says nothing is sent');
assert.ok(!tags.includes('button') && !tags.includes('a') && !tags.includes('input'), 'nothing on the card is an action');
"""),
    )


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_the_draft_card_never_names_a_model_for_the_template(tmp_path):
    _run(
        tmp_path,
        _case_card_harness("""
const card = draftCard({text: 'To Receiving: a check on Purchase Receipt PR-9 is failing.', source: 'template', check_code: 'receipt_match', owner_role: 'Receiving', created_at: '2026-10-15T09:00:00+00:00'});
const { texts } = collect(card);
assert.ok(texts.some((text) => String(text).startsWith('Standard text')), 'the template says it is standard text');
assert.ok(!texts.some((text) => String(text).includes('model')), 'the template never names a model');
"""),
    )


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_the_case_panel_adds_the_draft_only_for_an_open_case_with_one(tmp_path):
    source = (WEB / "invoice.js").read_text()
    assert "function casePanel(" in source
    assert "caseResult.status === 'open' ? caseResult : null" in source
    assert "if (openCase?.draft) root.append(draftCard(openCase.draft))" in source


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_the_case_surface_moves_no_focus():
    """Nothing on the card is a control, so no helper may touch focus or tab order."""
    source = (WEB / "invoice.js").read_text()
    helpers = "".join(_function(source, name) for name in CASE_FUNCTIONS) + _function(
        (WEB / "attention.js").read_text(), "caseCell"
    )
    for forbidden in ("focus(", "actionButton(", "tabindex", "autofocus"):
        assert forbidden not in helpers, forbidden


def test_every_class_the_case_surface_writes_has_a_style():
    html = (WEB / "index.html").read_text()
    css = re.search(r"<style>([\s\S]*?)</style>", html).group(1)
    tokens = set()
    for module in ("invoice.js", "attention.js"):
        for value in re.findall(r"class: '([^']*)'", (WEB / module).read_text()):
            tokens.update(value.split())
    assert {"finding", "finding-head", "finding-code", "muted", "mono"} <= tokens
    missing = sorted(name for name in tokens if f".{name}" not in css)
    assert not missing, f"these classes have no stylesheet rule: {missing}"


def test_the_invoice_view_reads_a_missing_case_as_nothing_to_show():
    source = (WEB / "invoice.js").read_text()
    assert re.search(r"api\(`/invoices/\$\{encodeURIComponent\(invoiceId\)\}/case`\)\.catch\(", source)
    assert "casePanel(result" in source
    assert "result.status === 404" in source


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_a_payment_that_exists_comes_before_whatever_the_checks_say_now(tmp_path):
    """A supplier flagged after the money moved must not hide that the ledger entry is missing."""
    source = (WEB / "invoice.js").read_text()
    _run(
        tmp_path,
        "import assert from 'node:assert/strict';\n"
        + _function(source, "invoiceActions")
        + _function(source, "reviewProgress")
        + _function(source, "nextActionText")
        + """
const failed = (code, overridable = false) => ({ code, passed: false, requires_human: true, overridable });
const text = (detail, checks, approval = 'token') => {
  const full = { decision: { action: 'ESCALATE', reason: 'reason', policy_checks: checks }, ...detail };
  return nextActionText(full, invoiceActions(full), checks.some((check) => check.code === 'screening_flagged'), approval);
};
const flagged = [failed('screening_flagged')];
const settled = { state: 'CONFIRMED', confirmation_status: 'CONFIRMED' };
assert.match(text({ state: 'ERP_PENDING', payment: settled }, flagged), /does not send money/);
assert.match(text({ state: 'NEEDS_RECONCILIATION', payment: { state: 'SUBMITTED' } }, flagged), /Check it here/);
assert.match(text({ state: 'SUBMITTED', payment: { state: 'SUBMITTED' } }, flagged), /on its way/);
const withheld = { state: 'NEEDS_RECONCILIATION', withheld_reason: 'WITHHELD_SCREENING' };
assert.equal(text({ state: 'NEEDS_RECONCILIATION', payment: withheld, next_actions: [{ reason: 'Not sent.' }] }, []), 'Not sent.');
assert.match(text({ state: 'ESCALATED', payment: { state: 'FAILED' } }, flagged), /^Do not pay/);
assert.match(text({ state: 'ESCALATED', payment: null }, flagged), /^Do not pay/);
const unlinked = [failed('invoice_payable'), failed('erp_link_required')];
assert.match(text({ state: 'HELD', payment: null }, unlinked), /^Link this invoice to its bill/);
assert.match(text({ state: 'HELD', payment: null }, [...unlinked, ...flagged]), /^Do not pay/);
assert.match(text({ state: 'ESCALATED', payment: null }, [failed('accounting_invoice_match')]), /^Fix what failed/);
assert.match(text({ state: 'ESCALATED', payment: null }, [failed('amount_limit', true)]), /reviewer has to accept/);
assert.match(text({ state: 'ESCALATED', payment: null }, [failed('amount_limit', true)], 'off'), /approvals are turned off/);
""",
    )
