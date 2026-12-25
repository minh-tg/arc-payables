"""Short texts on the console must not claim more than the server knows."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / "src" / "arc_payables" / "web"
NODE = shutil.which("node")
STUB = r"""
import assert from 'node:assert/strict';
class El {
  constructor(tag) { this.tag = tag; this.children = []; this.attributes = {}; this.className = ''; this.style = {}; }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener() {}
  append(...children) { this.children.push(...children); }
}
globalThis.Node = El;
globalThis.document = {
  addEventListener() {},
  createElement: (tag) => new El(tag),
  createTextNode: (text) => { const node = new El('#text'); node.text = text; return node; },
};
globalThis.window = { addEventListener() {} };
globalThis.sessionStorage = { getItem() { return ''; } };
globalThis.fetch = async () => ({ok: true, json: async () => ({})});
const text = (node) => [].concat(node).map((item) => item?.text ?? (item?.children ? text(item.children) : '')).join(' ');
"""


def _run(tmp_path, script: str) -> None:
    for module in WEB.glob("*.js"):
        shutil.copy(module, tmp_path / module.name)
    (tmp_path / "package.json").write_text(json.dumps({"type": "module"}))
    runner = tmp_path / "check.mjs"
    runner.write_text(STUB + script)
    result = subprocess.run([NODE, str(runner)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


pytestmark = pytest.mark.skipif(NODE is None, reason="node is required to run the console modules")


def test_checks_that_could_not_run_are_not_called_an_unclear_payment(tmp_path):
    _run(
        tmp_path,
        """
const { stateLabel } = await import('./app.js');
const { nextActionText } = await import('./invoice.js');
assert.equal(stateLabel('NEEDS_RECONCILIATION', null), 'Checks did not run');
assert.equal(stateLabel('NEEDS_RECONCILIATION', {state: 'FAILED'}), 'Checks did not run');
assert.equal(stateLabel('NEEDS_RECONCILIATION', {state: 'NEEDS_RECONCILIATION'}), 'Payment unclear');
assert.equal(stateLabel('HELD', null), 'HELD');
const next = nextActionText({state: 'NEEDS_RECONCILIATION', next_actions: []}, {blocking: []}, false, 'on');
assert.match(next, /checks could not run/);
""",
    )


def test_the_button_that_can_send_a_payment_says_so(tmp_path):
    _run(
        tmp_path,
        """
const { nextActionText } = await import('./invoice.js');
const detail = {state: 'NEEDS_RECONCILIATION', payment: {state: 'NEEDS_RECONCILIATION'}};
assert.match(nextActionText(detail, {reconcile: true, blocking: []}, false, 'on'), /can still go out now/);
""",
    )
    assert "'Check or finish payment'" in (WEB / "invoice.js").read_text()


def test_the_month_end_comparison_matches_only_without_open_findings(tmp_path):
    _run(
        tmp_path,
        """
const { reconciliationResult } = await import('./payments.js');
const said = (blocking, review) => text(reconciliationResult({blocking, review, findings: [], records: 1, observations: 1}));
assert.match(said(0, 0), /Everything matches/);
assert.doesNotMatch(said(0, 3), /Everything matches/);
assert.match(said(0, 3), /3 to look at/);
assert.match(said(1, 3), /1 problem .*3 more to look at/);
""",
    )


def test_a_comparison_that_could_not_read_the_blockchain_shows_no_counts(tmp_path):
    _run(
        tmp_path,
        """
const { reconciliationResult } = await import('./payments.js');
const said = (coverage) => text(reconciliationResult({blocking: 1, review: 0, findings: [], records: 0, observations: 0, coverage}));
assert.match(said({error: 'HTTPStatusError'}), /Payments here not compared/);
assert.match(said({error: 'HTTPStatusError'}), /could not be read, try again in a minute/);
assert.match(said({complete_from_block: 0}), /Payments here 0/);
""",
    )


def test_the_payments_page_says_how_far_the_blockchain_was_compared(tmp_path):
    _run(
        tmp_path,
        """
const { comparedNote, reconciliationResult } = await import('./payments.js');
const at = '2026-12-24T14:00:00+00:00';
const note = (status) => { const made = comparedNote(status); return made ? text([made]) : null; };
assert.equal(note(null), null);
assert.equal(note({compared_through: null, caught_up: false, unknown_payments: 0}), null);
assert.match(note({compared_through: at, caught_up: true, unknown_payments: 0}), /Compared up to .*2026.*No unknown payments/);
assert.doesNotMatch(note({compared_through: at, caught_up: false, unknown_payments: 0}), /No unknown/);
assert.match(note({compared_through: at, caught_up: true, unknown_payments: 2}), /2 payments this app doesn't know/);
const part = text(reconciliationResult({blocking: 0, review: 1, findings: [], records: 0, observations: 0, coverage: {complete_from_block: 5, compared_through: at}}));
assert.match(part, /everything up to .*2026.* and the newest day/);
const stuck = text(reconciliationResult({blocking: 0, review: 1, findings: [], records: 0, observations: 0, coverage: {complete_from_block: 5, compared_through: at, newest_read: false}}));
assert.match(stuck, /did not answer for the rest/);
assert.doesNotMatch(stuck, /newest day/);
""",
    )


def test_the_history_page_counts_open_payments_it_does_not_list(tmp_path):
    _run(
        tmp_path,
        """
const { openPayments } = await import('./audit.js');
assert.equal(openPayments({settled: 27, unconfirmed: 1, failed: 1, in_flight: 2, settled_not_recorded: 3}), 6);
assert.equal(openPayments({}), 0);
""",
    )


def test_the_history_check_claims_signatures_only_when_it_compared_them(tmp_path):
    _run(
        tmp_path,
        """
const { signatureNote } = await import('./audit.js');
assert.match(signatureNote({signature_anchor: 'configured_signer'}), /signed with your key/);
assert.match(signatureNote({signature_anchor: 'not_configured'}), /were not checked/);
""",
    )


def test_a_file_that_only_verifies_a_wallet_is_not_called_a_new_wallet(tmp_path):
    _run(
        tmp_path,
        """
const { previewNotes } = await import('./csvimport.js');
const notes = previewNotes({changed_suppliers: ['Acme'], ignored_columns: []});
assert.match(notes[0], /or whether it is verified, for: Acme/);
""",
    )


def test_each_invoice_tab_lists_what_its_name_says(tmp_path):
    _run(
        tmp_path,
        """
const { tabsOf } = await import('./queue.js');
const tabs = (state, rejected = false, payment = null) => tabsOf({state, rejected, payment}).join(' ');
assert.equal(tabs('ELIGIBLE'), 'all todo ready');
assert.equal(tabs('ESCALATED'), 'all todo');
assert.equal(tabs('ERP_RECORDED'), 'all paid');
assert.equal(tabs('ERP_PENDING'), 'all todo paid', 'paid, and someone still has to book it');
assert.equal(tabs('CONFIRMED'), 'all todo paid', 'paid, and the booking has not started');
assert.equal(tabs('NEEDS_RECONCILIATION'), 'all todo', 'an unclear payment is not listed as paid');
assert.equal(tabs('FAILED'), 'all todo');
assert.equal(tabs('ELIGIBLE', true), 'all', 'a rejected invoice is not ready to pay');
assert.equal(tabs('NEEDS_RECONCILIATION', true, {state: 'NEEDS_RECONCILIATION'}), 'all todo', 'its payment is still open');
assert.equal(tabs('ERP_PENDING', true, {state: 'CONFIRMED'}), 'all todo paid', 'its payment is still not booked');
assert.equal(tabs('FAILED', true, {state: 'FAILED'}), 'all');
""",
    )


def test_the_box_at_the_top_follows_the_current_state_and_not_an_old_result(tmp_path):
    _run(
        tmp_path,
        """
const { nextStepBox } = await import('./invoice.js');
const record = {check_code: 'accounting_match', fix: 'source_record'};
const openCase = {items: [record, {check_code: 'amount_limit', fix: 'human_review'}]};
const none = {blocking: []};
const pay = {blocking: [], pay: true};
const blocked = {blocking: [{code: 'accounting_match'}]};
const box = (detail, actions, flagged = false) => nextStepBox(detail, actions, flagged, openCase);
assert.deepEqual(box({state: 'ELIGIBLE'}, pay), {tone: 'good', fixes: [], beforePaying: true});
assert.deepEqual(box({state: 'HELD'}, blocked), {tone: 'critical', fixes: [record], beforePaying: true});
assert.deepEqual(box({state: 'HELD'}, blocked, true).fixes, [], 'a risk match comes first');
assert.deepEqual(box({state: 'HELD', rejected: true}, blocked).fixes, []);
for (const old of [pay, blocked]) {
  assert.deepEqual(box({state: 'NEEDS_RECONCILIATION'}, old), {tone: 'warning', fixes: [], beforePaying: true});
}
assert.equal(box({state: 'NEEDS_RECONCILIATION'}, blocked, true).tone, 'critical', 'a risk match stays red');
const retry = box({state: 'ELIGIBLE', payment: {state: 'FAILED'}}, pay);
assert.ok(retry.beforePaying, 'a possible duplicate is shown again before a second attempt');
assert.equal(box({state: 'NEEDS_RECONCILIATION', payment: {state: 'NEEDS_RECONCILIATION'}}, {...none, reconcile: true}).tone, 'critical');
assert.equal(box({state: 'ERP_RECORDED', payment: {state: 'CONFIRMED'}}, none).beforePaying, false);
""",
    )


def test_the_page_says_whose_approval_is_missing(tmp_path):
    _run(
        tmp_path,
        """
const { nextActionText, reviewProgress } = await import('./invoice.js');
const detail = (approvals_needed, approved_by) => ({state: 'ESCALATED', next_actions: [{action: 'review', approvals_needed, approved_by}]});
const actions = {approve: true, blocking: []};
assert.match(nextActionText(detail(1, []), actions, false, 'oidc'), /^A reviewer has to accept/);
assert.match(nextActionText(detail(2, []), actions, false, 'oidc'), /needs two people.*Nothing is paid yet/);
assert.match(nextActionText(detail(2, ['dana']), actions, false, 'oidc'), /^dana approved. A second person/);
assert.equal(reviewProgress(detail(2, ['dana']), 'dana').mine, true);
assert.equal(reviewProgress(detail(2, ['dana']), 'kim').mine, false);
assert.equal(reviewProgress(detail(2, ['dana'])).mine, false, 'shared keys do not say who is at the screen');
""",
    )


def test_the_overview_does_not_say_that_unchecked_invoices_passed(tmp_path):
    """The amount comes from a trial run of the checks. The invoice list still shows those invoices as new."""
    _run(
        tmp_path,
        """
globalThis.document.getElementById = () => null;
globalThis.document.createElementNS = (_, tag) => new El(tag);
globalThis.document.body = new El('body');
El.prototype.querySelectorAll = () => [];
const answers = {
  '/attention': {items: [], critical: 0, warning: 0},
  '/plan': {planned_spend_usdc: '250', spendable_usdc: '3000'},
};
globalThis.fetch = async (url) => {
  const body = Object.entries(answers).find(([path]) => String(url).endsWith(path));
  return {ok: Boolean(body), status: body ? 200 : 404, headers: {get: () => null}, text: async () => JSON.stringify(body?.[1] ?? {})};
};
const { renderOverview } = await import('./overview.js');
const root = new El('main');
await renderOverview(root);
const shown = text(root);
assert.match(shown, /Can be paid .*Would pass the checks/);
assert.doesNotMatch(shown, /Passed all checks|Ready to pay/);
assert.match(shown, /Needs attention .*Nothing to do/);
assert.doesNotMatch(shown, /0 critical/);
const card = async () => {
  const page = new El('main');
  await renderOverview(page);
  return text(page);
};
answers['/attention'].items = [{code: 'payments_stopped', severity: 'warning', summary: 'All payments are stopped.'}];
assert.match(await card(), /Can be paid .*Payments are stopped .*Due in 30 days/);
assert.doesNotMatch(await card(), /Would pass the checks/);
answers['/attention'].items = [];
answers['/plan'].planned_spend_usdc = '0';
assert.match(await card(), /No open invoices .*Due in 30 days/);
answers['/plan'].excluded = [{invoice_id: 'held'}];
assert.match(await card(), /No open invoice can be paid yet .*Due in 30 days/);
const missing = /2 invoices without an exchange rate are not counted/g;
for (const shortfall of [false, true]) {
  const forecast = {due_within_horizon_usdc: '0', reserve_floor_usdc: '0', shortfall, shortfall_date: '2026-10-22', shortfall_usdc: '400'};
  answers['/forecast?days=30'] = {...forecast, not_counted_invoice_ids: ['a', 'b']};
  assert.equal((await card()).match(missing)?.length, 2);
  assert.doesNotMatch(await card(), /Includes invoices on hold|Everything due in the next/);
  answers['/forecast?days=30'] = {...forecast, not_counted_invoice_ids: []};
  assert.match(await card(), /Includes invoices on hold/);
  assert.doesNotMatch(await card(), missing);
}
""",
    )


def test_the_demo_guide_stays_open_until_every_step_is_done(tmp_path):
    _run(
        tmp_path,
        """
const app = await import('./app.js');
const { demoJourney } = await import('./journey.js');
const failed = {policy_checks: [{passed: false, overridable: false}]};
const good = (state, decision) => ({invoice: {id: 'demo-invoice-legitimate'}, state, decision});
const bad = (decision) => ({invoice: {id: 'demo-invoice-suspicious'}, state: 'ESCALATED', decision});
const guide = (...rows) => demoJourney(rows, {demo_available: true, mode: 'demo'});
const paid = good('ERP_RECORDED', {policy_checks: []});
assert.ok('open' in guide(good('RECEIVED', null), bad(null)).attributes);
assert.ok('open' in guide(paid, bad(null)).attributes, 'paying the good invoice hid the bad one');
assert.ok('open' in guide(paid, bad(failed)).attributes, 'the history step is still open');
globalThis.sessionStorage = { getItem: (key) => (key === 'demo_audit_verified' ? 'true' : '') };
const finished = guide(paid, bad(failed));
assert.ok(!('open' in finished.attributes));
assert.match(text(finished), /All four steps are done/);
""",
    )


def test_every_reason_for_a_new_pay_plan_has_words(tmp_path):
    """The codes in worker.py used to be printed as they are."""
    codes = sorted(set(re.findall(r'reason="([a-z_]+)"', (WEB.parent / "worker.py").read_text())))
    assert "replan_before_next_payment" in codes
    _run(
        tmp_path,
        """
const { humanizeCode, planResult, orderedBy } = await import('./app.js');
for (const code of CODES) {
  const guessed = code.replaceAll('_', ' ');
  assert.notEqual(humanizeCode(code).toLowerCase(), guessed, code);
}
assert.deepEqual(planResult('executed', 'replan_before_next_payment'), {label: 'Tried to pay', tone: '', why: ''});
assert.equal(planResult('deferred', 'action_budget_exhausted').why, 'The rest waits for the next run');
assert.equal(orderedBy('heuristics'), 'Fixed rules');
""".replace("CODES", json.dumps(codes)),
    )


def test_payments_in_a_run_do_not_push_out_the_reason_for_a_new_plan(tmp_path):
    _run(
        tmp_path,
        """
const { stepNotes } = await import('./worker.js');
const paid = {status: 'executed', reason: 'replan_before_next_payment'};
const again = {status: 'invalidated', reason: 'prepayment_evidence_changed'};
assert.deepEqual(stepNotes({detail: {plans: [paid, paid, paid, again]}}), ['Planned again: Something changed just before paying']);
assert.deepEqual(stepNotes({detail: {plans: [paid, paid, paid, {status: 'empty', reason: 'no_payable_candidates'}]}}), []);
assert.equal(stepNotes({detail: {plans: [again, again, again, again]}}).at(-1), 'See Invoices for more.');
""",
    )


def test_the_console_has_an_icon():
    link = re.search(r'<link rel="icon" href="([^"]+)"', (WEB / "index.html").read_text())
    assert link and (WEB / link[1]).read_text().startswith("<svg")


def test_the_note_about_a_simulated_payment_goes_by_the_payment(tmp_path):
    _run(
        tmp_path,
        """
globalThis.fetch = async () => ({ok: true, json: async () => ({states: {
  ERP_RECORDED: {plain: 'The supplier is paid.', simulated: 'It was simulated.'}, HELD: {plain: 'On hold.', simulated: null},
}})});
const { plainWords } = await import('./app.js');
await new Promise((done) => setTimeout(done, 0));
assert.equal(text(plainWords('states', 'ERP_RECORDED', true)), 'The supplier is paid. It was simulated.');
assert.equal(text(plainWords('states', 'ERP_RECORDED', false)), 'The supplier is paid.');
assert.equal(text(plainWords('states', 'ERP_RECORDED', undefined)), 'The supplier is paid.');
assert.equal(text(plainWords('states', 'HELD', true)), 'On hold.');
""",
    )
    invoice, payments = ((WEB / name).read_text() for name in ("invoice.js", "payments.js"))
    assert "plainWords('states', detail.state, detail.payment?.simulated)" in invoice
    assert "plainWords('outcomes', report.outcome.code, settlement.simulated)" in payments
    assert "plainWords('confirmations', settlement.confirmation_status, settlement.simulated)" in payments


def test_the_customer_list_is_hidden_only_when_nobody_owes_anything(tmp_path):
    _run(
        tmp_path,
        """
El.prototype.querySelectorAll = () => [];
const { customersPanel } = await import('./treasury.js');
const owed = (external_id, days_until_expected) => ({external_id, days_until_expected, expected_date: '2026-12-30', amount_usdc: '10'});
assert.equal(customersPanel({inflows_read: true, inflows: [], later_inflows: []}, true), null);
assert.match(text(customersPanel({inflows_read: false, inflows: [], later_inflows: []}, false)), /could not be read/);
assert.match(text(customersPanel({inflows_read: true, inflows: [], later_inflows: [owed('LATER', 45)]}, false)), /LATER .*in 45 days/);
const full = text(customersPanel({inflows_read: true, inflows: [owed('LATE', -5), owed('SOON', 5)], later_inflows: [owed('LATER', 45)]}, false));
assert.match(full, /LATE .*5 days overdue .*SOON .*in 5 days .*LATER/);
assert.doesNotMatch(full, /Mark as received/, 'the books decide, not this page');
""",
    )


def test_an_amount_without_an_exchange_rate_is_not_called_usdc(tmp_path):
    _run(
        tmp_path,
        """
const { enoughBadge, owed } = await import('./app.js');
assert.equal(owed({amount: '9000', currency: 'EUR', amount_usdc: null}), '9,000.00 EUR');
assert.equal(owed({amount: '100', currency: 'EUR', amount_usdc: '110'}), '110.00 USDC');
assert.equal(text(enoughBadge({not_counted_invoice_ids: []})).trim(), 'Enough for everything due');
assert.equal(text(enoughBadge({not_counted_invoice_ids: ['a']})).trim(), 'Enough for the invoices counted');
""",
    )


def test_the_overview_says_when_the_automation_went_quiet(tmp_path):
    _run(
        tmp_path,
        """
const { quietAutomation } = await import('./overview.js');
const run = (minutes, outcome = 'ok') => ({last: {outcome, finished_at: new Date(Date.now() - minutes * 60000).toISOString()}});
const said = (status, deployment = {}) => { const made = quietAutomation(status, deployment); return made && text(made); };
assert.match(said(run(1440)), /Last run · 1440m ago/);
assert.match(said(null), /unavailable/);
assert.equal(said(run(1)), null);
assert.equal(said(run(1440), {hosted: true}), null, 'the hosted demo runs it once');
assert.equal(said({last: null}), null, 'already in the list');
assert.equal(said(run(1440, 'failed')), null, 'already in the list');
""",
    )


def test_supplier_screening_is_folded_only_while_every_supplier_is_clear(tmp_path):
    _run(
        tmp_path,
        """
const { screeningIsClear } = await import('./treasury.js');
const clear = {risk_tier: 'low', wallet_verified: true, screening_current: true};
assert.equal(screeningIsClear([]), true);
assert.equal(screeningIsClear([clear, clear]), true);
for (const problem of [{risk_tier: 'medium'}, {risk_tier: 'high'}, {risk_tier: null}, {wallet_verified: false}, {screening_current: false}]) {
  assert.equal(screeningIsClear([clear, {...clear, ...problem}]), false, JSON.stringify(problem));
}
""",
    )


def test_a_payment_row_has_one_status_and_opens_its_own_attempt(tmp_path):
    _run(
        tmp_path,
        """
const { paymentRow } = await import('./payments.js');
const row = {invoice_id: 'inv-1', payment_id: 'pay/2', invoice_number: 'A-1', supplier_id: 'S', amount_usdc: 5,
  confirmation_status: 'CONFIRMED', erp_status: 'RECORDED', recipient: '0xwallet', transaction_hash: '0xhash', simulated: false,
  outcome: {code: 'settled_and_recorded', success: true}};
const links = (made) => made.children.flatMap((cell) => cell.children).map((node) => node.attributes?.href).filter(Boolean);
const badges = (made) => made.children.flatMap((cell) => cell.children).filter((node) => String(node.className).startsWith('badge')).length;
assert.equal(badges(paymentRow(row)), 1);
assert.deepEqual(links(paymentRow(row)), ['#/invoice/inv-1', '#/payments/pay%2F2']);
assert.deepEqual(links(paymentRow({...row, payment_id: null})), ['#/invoice/inv-1', '#/payments/inv-1']);
assert.match(text(paymentRow({...row, simulated: true})), /Simulated/, 'a simulated payment must not look real');
assert.doesNotMatch(text(paymentRow(row)), /Simulated|later attempt/);
assert.match(text(paymentRow({...row, replaced: true, outcome: {code: 'failed'}})), /later attempt/);
""",
    )


def test_a_number_two_suppliers_use_shows_both_invoices(tmp_path):
    _run(
        tmp_path,
        """
El.prototype.querySelectorAll = () => [];
const { ApiError } = await import('./app.js');
const { lookupProblem } = await import('./payments.js');
const match = (invoice_id, supplier_id) => ({invoice_id, supplier_id, amount: '5', currency: 'EUR', outcome: {code: 'failed'}});
const root = new El('div');
root.append(...lookupProblem(new ApiError(409, {message: '2 invoices have the number 7.', matches: [match('a/1', 'ACME'), match('b', 'Bolt')]})));
assert.match(text(root), /2 invoices have the number 7\\. .*ACME .*5\\.00 EUR .*Bolt/);
const links = (node) => [node.attributes?.href, ...(node.children || []).flatMap(links)].filter(Boolean);
assert.deepEqual(links(root), ['#/payments/a%2F1', '#/payments/b']);
const plain = new El('div');
plain.append(...lookupProblem(new ApiError(404, {message: 'no payment matches'})));
assert.match(text(plain), /no payment matches/);
assert.deepEqual(links(plain), []);
""",
    )


def test_setup_folds_example_values_only_in_the_demo(tmp_path):
    _run(
        tmp_path,
        """
globalThis.document.getElementById = () => null;
globalThis.document.body = new El('body');
El.prototype.querySelectorAll = () => [];
let mode = 'demo';
const group = (name, state, value, complete = true) => ({name, summary: '', complete, requirements: [{env: name, state, value, breaks: ''}]});
globalThis.fetch = async () => ({ok: true, status: 200, headers: {get: () => null}, text: async () => JSON.stringify({
  ready: true, missing: [], demo_defaults: [], guard: {}, deployment: {mode},
  groups: [group('LIMIT', 'demo_default', 1000), group('UNUSED', 'off', null), group('FINE', 'set', 3), group('STAND_IN', 'set', 'mock'), group('GONE', 'missing', null, false)],
}), json: async () => ({})});
const { renderSetup } = await import('./setup.js');
const open = async () => {
  const root = new El('main');
  await renderSetup(root);
  return root.children.filter((node) => node.tag === 'section').map((node) => text(node)).filter((said) => /Without it/.test(said))
    .map((said) => said.match(/LIMIT|UNUSED|FINE|STAND_IN|GONE/)[0]);
};
assert.deepEqual(await open(), ['GONE']);
mode = 'testnet';
assert.deepEqual(await open(), ['LIMIT', 'UNUSED', 'STAND_IN', 'GONE']);
""",
    )
