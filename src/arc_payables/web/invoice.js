// One decision workspace. UI affordances never replace the server's policy or authorization.
import { actionButton, api, approvalToken, can, collapsible, usesOIDC, badge, confirmPayment, deploymentContext, errorPanel, explain, explainAction, formatTimestamp, h, humanizeCode, panel, plainWords, refresh, registerView, signedInAs, stateLabel, stateTone, table, formatAmount, formatDate } from './app.js';

export function invoiceActions(detail) {
  const checks = detail.decision?.policy_checks || [];
  const failed = checks.filter((check) => !check.passed);
  // The policy does not count an invoice that is not due yet as a blocker (policy.py
  // non_overridable_blockers): it waits. The console follows the same rule.
  const blocking = failed.filter((check) => !check.overridable && check.code !== 'payment_timing');
  const reviewable = failed.filter((check) => check.overridable && check.requires_human);
  // A failed payment is final: the server allows a new attempt once its permit has expired, so it
  // does not block evaluating, reviewing or paying again, and there is nothing left to reconcile.
  const live = Boolean(detail.payment) && detail.payment.state !== 'FAILED';
  const stopped = !live && (detail.next_actions || []).some((action) => action.action === 'allow_payments');
  const byHand = (detail.next_actions || []).some((action) => action.action === 'book_by_hand');
  return {
    blocking, reviewable,
    evaluate: !live,
    approve: !live && detail.decision?.action === 'ESCALATE' && reviewable.length > 0 && blocking.length === 0,
    pay: !live && detail.decision?.action === 'PAY_NOW' && failed.length === 0 && !stopped,
    stopped, byHand,
    writeback: !byHand && detail.payment?.confirmation_status === 'CONFIRMED' && detail.state !== 'ERP_RECORDED',
    reconcile: live && detail.state === 'NEEDS_RECONCILIATION',
  };
}

function short(hash) { return typeof hash === 'string' && hash.length > 20 ? `${hash.slice(0, 10)}…${hash.slice(-6)}` : hash || '—'; }
function field(label, id, placeholder) {
  const input = h('input', { id, placeholder, required: true });
  return { input, node: h('label', { class: 'field', for: id }, h('span', {}, label), input) };
}

// What to correct for one failing check. A record that a person can edit is named, a decision only a
// reviewer can take says so, and a missing record says there is nothing to open yet. While a blocking
// check fails, the approval control is not shown, so the reviewer's turn comes later. `blocked` comes
// from invoiceActions, the same list that hides the control.
function caseRecord(item, blocked, approvalOn = true, approvable = true) {
  if (item.fix === 'human_review') {
    if (blocked) return 'Here, by a reviewer, once the rest is fixed';
    if (!approvable) return 'Here, by a reviewer, once nothing else is holding it';
    return approvalOn ? 'Here, by a reviewer' : 'Here, by a reviewer, once approvals are turned on';
  }
  if (item.check_code === 'screening_flagged') return 'Investigate the match';
  if (!item.source_id) {
    return item.source_type === 'Treasury balance' ? 'Balance' : 'Missing. Create or link one.';
  }
  return h('span', {}, item.source_type, ' ', h('span', { class: 'mono' }, item.source_id));
}

// The case file: what failed, which record to correct and who usually handles it. Nothing here is a
// control. A cleared case is deliberately neutral, because passing checks are not an approval.
//
// `fixesAbove` is set when the records to correct are already in the box at the top of the page. The card
// then lists only what a reviewer decides, so no problem is on the page twice.
function caseCard(caseFile, blocked, approvalOn = true, approvable = true, fixesAbove = false) {
  const open = caseFile.status === 'open';
  const status = open ? 'Not solved' : caseFile.status === 'cleared' ? 'Solved' : humanizeCode(caseFile.status);
  // When every item is one a reviewer can accept, there is no record to correct.
  // approvable is the console's own approve decision (invoiceActions), the same one that shows the form.
  const allReview = (caseFile.items || []).length > 0 && caseFile.items.every((item) => item.fix === 'human_review');
  const reviewOnly = !blocked && approvable && allReview;
  // A sanctions match is not a record to correct, so nothing here may suggest fixing it and retrying.
  const flagged = (caseFile.items || []).some((item) => item.check_code === 'screening_flagged' && item.fix !== 'human_review');
  // Nor may any other row: whatever else is wrong with the invoice waits for the match.
  const waits = (item) => open && flagged && item.check_code !== 'screening_flagged';
  const lead = open && flagged
    ? 'Do not pay. This supplier matches a sanctions or risk list. Investigate the match first.'
    : open && caseFile.rejected
    ? 'A reviewer rejected this invoice. Once the problem is fixed, a reviewer has to reopen it.'
    : open
    ? allReview && !reviewOnly
      ? 'A reviewer can accept these, but something else is holding the invoice. See the next step above.'
      : reviewOnly
      ? approvalOn
        ? 'A reviewer has to decide on these.'
        : 'A reviewer could accept these, but approvals are turned off, so the invoice stays on hold.'
      : caseFile.last_checked_at
        ? 'Still on hold. Fix these first. The invoice is checked again on the next automatic run.'
        : 'Fix these first. The invoice is checked again on the next automatic run.'
    : caseFile.status === 'cleared'
      ? 'The last check found no problems.'
      : null;
  const events = caseFile.events || [];
  const history = h(
    'details',
    {},
    h('summary', {}, `What happened so far (${events.length})`),
    table(
      ['When', 'Event', 'Detail'],
      events.map((event) =>
        h('tr', {}, h('td', {}, formatTimestamp(event.at)), h('td', {}, humanizeCode(event.type)), h('td', {}, event.detail || '—')),
      ),
    ),
  );
  const checked = caseFile.last_checked_at ? `Checked again ${formatTimestamp(caseFile.last_checked_at)}` : open && caseFile.rejected ? 'Not checked while rejected' : 'Not checked again yet';
  if (open && !flagged && !caseFile.rejected && (fixesAbove || allReview)) {
    const reviews = (caseFile.items || []).filter((item) => item.fix === 'human_review');
    return panel(
      !reviews.length ? 'Status' : fixesAbove ? 'Then a reviewer decides on these' : 'A reviewer decides on these',
      fixesAbove || reviewOnly && approvalOn ? null : h('p', {}, lead),
      reviews.length ? table(
        ['Problem', 'Details', 'Usually handled by'],
        reviews.map((item) => h('tr', {},
          h('td', { style: 'font-weight: 600;' }, humanizeCode(item.check_code)),
          h('td', {}, item.detail, explainAction('checks', item.check_code) ? h('p', { class: 'muted' }, explainAction('checks', item.check_code)) : null),
          h('td', {}, item.owner_role),
        )),
      ) : null,
      h('p', { class: 'muted' }, `${checked}. The next automatic run checks it again.`),
      history,
    );
  }
  const card = panel(
    'What is wrong',
    h(
      'div',
      { class: 'finding-head' },
      badge(status, open ? 'warn' : 'neutral'),
      h('span', { class: 'finding-code' }, checked),
    ),
    lead ? h('p', {}, lead) : null,
    table(
      ['Problem', 'Where to fix it', 'Who usually fixes it'],
      (caseFile.items || []).map((item) =>
        h(
          'tr',
          {},
          h('td', {}, h('div', { style: 'font-weight: 500;' }, humanizeCode(item.check_code)), h('p', { class: 'muted' }, item.detail),
            !waits(item) && explainAction('checks', item.check_code) ? h('p', { class: 'muted' }, explainAction('checks', item.check_code)) : null),
          h('td', {}, waits(item) ? 'Wait for the screening match' : caseRecord(item, blocked, approvalOn, approvable)),
          h('td', {}, item.owner_role),
        ),
      ),
    ),
    history,
  );
  return card;
}

// One record to correct, as it stands in the box at the top: what is wrong, what to do, where and who.
function fixItem(item) {
  return h('div', { class: 'fix' },
    h('p', {}, h('strong', {}, humanizeCode(item.check_code)), ': ', item.detail),
    explainAction('checks', item.check_code) ? h('p', {}, explainAction('checks', item.check_code)) : null,
    h('p', { class: 'muted' }, caseRecord(item, true), ` · usually ${item.owner_role}`),
  );
}

// The planner's unsent note to the record owner. Text only: nothing here sends, copies or edits it,
// and the owner named in the text comes from the case, not from the model. A model-off deployment
// says so plainly rather than mentioning a model it never called.
function draftCard(draft) {
  const meta = draft.source === 'model'
    ? `Written by the language model, ${formatTimestamp(draft.created_at)}`
    : `Standard text, ${formatTimestamp(draft.created_at)}`;
  return collapsible(
    'Message you can send',
    h('div', { class: 'finding-head' }, badge('Not sent', 'neutral'), h('span', { class: 'finding-code' }, meta)),
    h('div', { class: 'check' }, h('span', { style: 'min-width:0;overflow-wrap:anywhere' }, draft.text)),
    h('p', { class: 'muted' }, 'Copy it into an email or chat if it helps. It is not sent from here.'),
  );
}

// A missing case is nothing to show. Any other failure is reported inside the case's own panel, so
// the rest of the invoice page still renders whatever the case route did. The unsent draft is a
// second card after the case card, only while the case is open.
function casePanel(result, blocked, approvalOn = true, approvable = true, fixesAbove = false) {
  if (result && result.status === 404) return [];
  if (result instanceof Error) return [panel('What is wrong', errorPanel(result))];
  return [caseCard(result, blocked, approvalOn, approvable, fixesAbove)];
}

// Whose approval is still missing. The server names everyone whose approval still counts; it may need one
// or two people, and it refuses the same person twice.
export function reviewProgress(detail, me = null) {
  const review = (detail.next_actions || []).find((action) => action.action === 'review');
  const by = review?.approved_by || [];
  const two = (review?.approvals_needed || 1) > 1;
  return {
    two, by, mine: two && me !== null && by.includes(me),
    text: !two ? '' : by.length ? `${by.join(', ')} approved. A second person has to approve too.` : 'This invoice needs two people to approve it.',
  };
}

// What to do next, in the server's order (service.py _next_actions): a payment that already exists comes
// first, because money that moved needs its ledger entry whatever the checks say now.
export function nextActionText(detail, actions, flagged, approval) {
  if (detail.state === 'ERP_RECORDED') return 'Nothing. This invoice is paid and booked.';
  if (actions.byHand) return detail.next_actions[0].reason;
  if (actions.writeback) return 'The supplier is paid, but the payment is not booked yet. Book it again. This does not send money.';
  // Authorized, no transaction on record, and not going out now. The server knows which of the reasons it is.
  if (actions.reconcile && detail.payment.withheld_reason) return detail.next_actions[0].reason;
  if (actions.reconcile) return 'It is not clear whether the payment went through. Check it here. If it was not sent, it can still go out now. Do not pay it another way.';
  if (detail.payment && detail.payment.state !== 'FAILED') return 'The payment is on its way. See its status below.';
  if (flagged) return 'Do not pay. This supplier matches a sanctions or risk list. Check the match against the original list.';
  if (detail.rejected) return `A reviewer rejected this invoice. A reviewer has to reopen it first${actions.approve && approval !== 'off' ? ' or approve it' : ''}.`;
  if (detail.state === 'NEEDS_RECONCILIATION') return 'The checks could not run. Run them again. Nothing was paid.';
  if (actions.blocking.some((check) => check.code === 'erp_link_required')) return 'Link this invoice to its bill in the accounting system, then run the checks again.';
  if (actions.blocking.length) return 'Fix what failed, then run the checks again. A reviewer cannot approve this invoice until then.';
  if (actions.stopped) return 'All checks passed, but all payments are stopped. An approver can allow them again under Setup.';
  if (actions.pay) return 'All checks passed. Check the amount and the wallet, then pay.';
  if (actions.approve && approval === 'off') return 'This needs a reviewer, but approvals are turned off. Set APPROVAL_TOKEN to turn them on.';
  const review = reviewProgress(detail);
  if (actions.approve && review.two) return `${review.text} Nothing is paid yet.`;
  if (actions.approve) return 'A reviewer has to accept the problems below. The checks then run again. Nothing is paid yet.';
  return detail.decision ? detail.decision.reason : 'Run the checks. This does not pay anything.';
}

// The box at the top: its colour, the records to correct, and whether the notes on a possible duplicate
// belong beside it. A failed payment can be tried again, so it counts as no payment here. When the last
// checks could not run, the stored result is an old one and neither its colour nor its problems apply.
export function nextStepBox(detail, actions, flagged, openCase) {
  const live = Boolean(detail.payment) && detail.payment.state !== 'FAILED';
  if (live) return { tone: actions.byHand || actions.writeback || actions.reconcile ? 'critical' : '', fixes: [], beforePaying: false };
  if (detail.state === 'NEEDS_RECONCILIATION' && !detail.rejected && !flagged) return { tone: 'warning', fixes: [], beforePaying: true };
  // With a sanctions or risk match, or after a rejection, correcting a record is not the next step.
  const fixes = openCase && !flagged && !detail.rejected && actions.blocking.length
    ? (openCase.items || []).filter((item) => item.fix !== 'human_review') : [];
  const tone = flagged || actions.blocking.length ? 'critical' : actions.approve || detail.rejected ? 'warning' : actions.pay ? 'good' : '';
  return { tone, fixes, beforePaying: true };
}

// The result this page shows, sent along with a decision. The server refuses if there is a newer one, so nobody
// approves something they never saw. Accepting the reserve problem is about the balance too, and only the
// evidence hash covers that.
export function shownResult(decision, accepted = []) {
  return decision.review_hash && !accepted.includes('cash_reserve')
    ? { review_hash: decision.review_hash }
    : { evidence_hash: decision.evidence_hash };
}

// Answers that mean this page is out of date. It loads again and says why on top of the new result.
const OUT_OF_DATE = new Set([
  'result_changed', 'not_escalated', 'blocked_by_evidence', 'incomplete_review', 'invalid_review_scope',
  'invoice_already_settled', 'evidence_changed_after_evaluation', 'invoice_changed_after_evaluation', 'payment_not_eligible',
]);
let notice = null;

async function renderInvoice(root, [invoiceId]) {
  if (!invoiceId) { root.append(h('p', { class: 'muted' }, 'Choose an invoice from the list.')); return; }
  const [detail, events, suppliers, setup, caseResult] = await Promise.all([
    api(`/invoices/${encodeURIComponent(invoiceId)}`), api(`/invoices/${encodeURIComponent(invoiceId)}/events`), api('/suppliers'), api('/setup').catch(() => null),
    api(`/invoices/${encodeURIComponent(invoiceId)}/case`).catch((error) => error),
  ]);
  const invoice = detail.invoice, decision = detail.decision;
  // /suppliers lists only suppliers with an open invoice, so a fully paid supplier falls back to the
  // record as it was at this invoice's last evaluation, and the page says which one it shows.
  const liveSupplier = suppliers.find((item) => item.supplier_id === invoice.supplier_id);
  const snapshot = detail.evidence?.supplier;
  const supplier = liveSupplier || (snapshot ? { supplier_id: snapshot.id, name: snapshot.name, wallet: snapshot.approved_wallet, wallet_verified: snapshot.wallet_verified, fromSnapshot: true } : undefined);
  const actions = invoiceActions(detail);
  const flagged = actions.blocking.some((check) => check.code === 'screening_flagged');
  const base = `/invoices/${encodeURIComponent(invoiceId)}`;
  const feedback = h('div', { role: 'status', 'aria-live': 'polite' });
  const mutate = async (path, options = {}) => {
    try {
      await api(path, { method: 'POST', ...options });
    } catch (error) {
      if (!OUT_OF_DATE.has(error.detail?.code)) throw error;
      notice = { invoiceId, text: error.detail.message };
    }
    await refresh();
    document.getElementById('page-notice')?.focus();
  };

  root.append(h('p', { class: 'crumbs' }, h('a', { href: '#/queue' }, 'Invoices'), ` / ${invoice.invoice_number}`));
  if (notice?.invoiceId === invoiceId) root.append(h('section', { id: 'page-notice', class: 'card finding warning', role: 'alert', tabindex: '-1' }, h('p', {}, notice.text)));
  notice = null;
  root.append(h('div', { class: 'invoice-summary' },
    h('div', {},
      h('div', { class: 'invoice-summary-title' }, h('h2', { class: 'section-title' }, supplier?.name || invoice.supplier_id), badge(stateLabel(detail.state, detail.payment), stateTone(detail.state))),
      h('p', { class: 'muted' }, `${invoice.invoice_number} · due ${formatDate(invoice.due_date)}`),
      plainWords('states', detail.state, detail.payment?.simulated)),
    h('div', { class: 'invoice-amount' }, formatAmount(invoice.amount), h('span', { class: 'muted' }, ` ${invoice.currency}`)),
  ));
  const stages = h('ol', { class: 'payment-stages', 'aria-label': 'Payment progress' },
    [['Checked', Boolean(decision)], ['Authorized', Boolean(detail.payment)], ['Paid', detail.payment?.confirmation_status === 'CONFIRMED'], ['Booked', detail.state === 'ERP_RECORDED']].map(([label, complete]) => h('li', { class: complete ? 'done' : '' }, `${complete ? '✓ ' : ''}${label}`)),
  );
  // Before a payment exists there is nothing to follow yet.
  if (detail.payment) root.append(stages);
  const openCase = caseResult && !(caseResult instanceof Error) && caseResult.status === 'open' ? caseResult : null;
  const { tone, fixes, beforePaying } = nextStepBox(detail, actions, flagged, openCase);
  const caseNodes = casePanel(caseResult, actions.blocking.length > 0, setup?.deployment?.approval !== 'off', actions.approve, fixes.length > 0);
  root.append(...caseNodes);
  const addressesMatch = supplier?.wallet && invoice.invoice_payee_address && supplier.wallet.toLowerCase() === invoice.invoice_payee_address.toLowerCase();
  const addressBadge = !invoice.invoice_payee_address
    ? badge('None', 'neutral')
    : addressesMatch
      ? badge('Same as the supplier record', 'good')
      : badge('Different', 'warn');

  // Only the wallet on the supplier record can receive a payment, and the pay control below refuses an
  // unverified one. The copy states that rather than promising a payment the console would refuse.
  const hasWallet = Boolean(supplier?.wallet);
  // Where a payment actually went is in its permit, not in the supplier record, which can change later.
  const paidTo = detail.payment?.recipient || null;
  // Where the supplier record comes from decides where to correct it.
  const walletHelp = setup?.deployment?.csv_import_available
    ? 'Upload your list again with supplier_wallet filled in and yes under wallet_verified.'
    : 'Do this in the supplier record in your accounting system.';
  const destinationReady = hasWallet && Boolean(supplier?.wallet_verified);
  const addressNote = !invoice.invoice_payee_address
    ? 'The invoice does not show a wallet.'
    : addressesMatch
      ? 'The invoice shows the same wallet.'
      : 'This can be a sign of fraud. Nothing is paid to this address.';

  root.append(panel('Supplier wallet',
    h('div', { class: 'destination-grid' },
      h('div', { class: 'destination trusted' },
        h('h3', {}, supplier?.fromSnapshot ? 'Supplier record at the last check' : 'Supplier record'),
        h('p', { class: 'mono' }, supplier?.wallet || 'No wallet'),
        badge(supplier?.wallet_verified ? 'Verified' : 'Not verified', supplier?.wallet_verified ? 'good' : 'bad'),
        h('p', { class: 'muted destination-note' }, detail.payment?.confirmation_status === 'CONFIRMED' ? (paidTo && supplier?.wallet && paidTo.toLowerCase() !== supplier.wallet.toLowerCase() ? (supplier.fromSnapshot ? 'Paid to a different wallet than the one in the record at the last check. See the payment below.' : 'Paid to a different wallet than the one in the record now. See the payment below.') : 'Already paid. See the payment below.') : detail.payment && detail.payment.state !== 'FAILED' ? 'A payment is on its way. See its status below.' : destinationReady ? 'Payments go here.' : hasWallet ? `This wallet has to be verified before it can be paid. ${walletHelp}` : `This supplier has no wallet yet. ${walletHelp}`),
      ),
      h('div', { class: 'destination' },
        h('h3', {}, 'On the invoice'),
        h('p', { class: 'mono' }, invoice.invoice_payee_address || 'None'),
        addressBadge,
        h('p', { class: 'muted destination-note' }, addressNote),
      ),
    ),
    h('p', { class: 'guide-note' }, `Bill in accounting: ${invoice.purchase_invoice_id || 'not linked'}`),
  ));

  let linkPanel = null;
  // While the supplier is flagged, linking is not the next step, so the form is not offered. A rejected invoice
  // has to be reopened first.
  if (!invoice.purchase_invoice_id && !detail.payment && !detail.rejected && !flagged && can('operate')) {
    const payable = field('Number of the bill', 'linked-payable', 'For example ACC-PINV-2026-00012');
    const reviewer = usesOIDC() ? null : field('Reviewer', 'link-reviewer', 'Your name');
    linkPanel = panel('Link the bill in the accounting system',
      h('p', { class: 'muted' }, usesOIDC() ? 'The amount and the supplier wallet come from that bill.' : 'The amount and the supplier wallet come from that bill. You need an approval token to link it.'),
      h('div', { class: 'review-fields' }, payable.node, reviewer?.node),
      actionButton('Link', async () => {
        if (!payable.input.reportValidity() || (reviewer && !reviewer.input.reportValidity())) return;
        await mutate(`${base}/link`, { approval: true, body: { purchase_invoice_id: payable.input.value.trim(), ...(reviewer ? { reviewer: reviewer.input.value.trim() } : {}) } });
      }, feedback),
    );
  }

  const copy = h('div', { class: 'next-step-copy' },
    h('h2', {}, fixes.length ? 'Fix this first' : 'Next step'),
    fixes.map(fixItem),
    h('p', {}, nextActionText(detail, actions, flagged, setup?.deployment?.approval)),
  );
  const next = h('section', { class: `card finding next-step ${tone}` }, copy);
  const controls = h('div', { class: 'action-row' });
  if (actions.evaluate && !detail.rejected && can('operate')) controls.append(actionButton(decision ? 'Run checks again' : 'Run checks', () => mutate(`${base}/evaluate`), feedback, { class: !decision || fixes.length ? 'btn-primary' : '', 'data-action': 'evaluate' }));
  if (actions.pay && can('pay')) controls.append(actionButton(setup?.deployment?.payment_provider === 'mock' ? 'Pay (simulated)' : 'Pay', async () => {
    // Re-read the mode at the moment of confirmation. Unknown/missing metadata must fail closed.
    const deployment = await deploymentContext();
    if (!supplier?.wallet || !supplier.wallet_verified) throw new Error('The supplier wallet has to be verified first.');
    // The wallet the checks ran on, because that is the one shownResult() stands for.
    const checked = { ...supplier, wallet: snapshot?.approved_wallet || supplier.wallet };
    if (await confirmPayment(invoice, checked, deployment)) await mutate(`${base}/payment`, { body: shownResult(decision) });
  }, feedback, { class: 'btn-primary', disabled: !supplier?.wallet_verified, 'data-action': 'review-payment' }));
  if (actions.writeback && can('operate')) controls.append(actionButton('Book the payment again', () => mutate(`${base}/payment/erp-writeback`), feedback, { class: 'btn-primary' }));
  if (actions.byHand && can('operate')) {
    const entry = field('Number of the entry', 'by-hand-entry', 'ACC-PAY-2026-00012');
    copy.append(entry.node);
    controls.append(actionButton('I booked it by hand', async () => {
      if (!entry.input.reportValidity()) return;
      await mutate(`${base}/payment/booked-by-hand`, { body: { entry_id: entry.input.value.trim() } });
    }, feedback, { class: 'btn-primary', 'data-action': 'booked-by-hand' }));
  }
  if (actions.reconcile && can('pay')) controls.append(actionButton('Check or finish payment', () => mutate(`${base}/payment/reconcile`), feedback));
  if (detail.payment) controls.append(h('a', { class: 'btn', href: `#/payments/${encodeURIComponent(invoice.id)}` }, 'Payment details'));
  copy.append(feedback);
  if (controls.childElementCount) next.append(controls);
  // What to do comes before the evidence for it: a held invoice can list a dozen checks.
  root.querySelector(detail.payment ? '.payment-stages' : '.invoice-summary').after(next, ...(linkPanel ? [linkPanel] : []));
  // The approval form answers the case, so it sits directly under it.
  const placeReview = (node) => (caseNodes.at(-1) || linkPanel || next).after(node);

  if (decision) {
    const ADVISORY_CHECKS = new Set(['duplicate_number_other_supplier', 'similar_amount_recent', 'history_insufficient']);
    const checks = decision.policy_checks || [];
    const advisory = checks.filter((check) => ADVISORY_CHECKS.has(check.code));
    const material = checks.filter((check) => !ADVISORY_CHECKS.has(check.code));
    const advisoryNote = advisory.length
      ? ` ${advisory.length} ${advisory.length === 1 ? 'note' : 'notes'} for information.`
      : '';
    // While a case is open, its table above is the one list of what failed and who fixes it, so the
    // full evidence starts closed instead of listing every failure a second time.
    const caseOpen = Boolean(openCase?.items?.length);
    const passedCount = material.filter((check) => check.passed).length;
    // The case lists only what someone has to fix; a check that failed for another reason (an invoice
    // that is not due yet) is shown here, so closing the full table hides nothing that still fails.
    if (caseOpen) {
      const inCase = new Set((caseResult.items || []).map((item) => item.check_code));
      const alsoFailing = material.filter((check) => !check.passed && !inCase.has(check.code));
      if (alsoFailing.length) {
        caseNodes[0].querySelector('details').before(...alsoFailing.map((check) => h('p', { class: 'muted' },
          `Also not passed: ${humanizeCode(check.code)}. ${check.detail} ${explainAction('checks', check.code) || ''}`)));
      }
    }
    // Two notes are worth a look before money goes out, even though they do not stop the payment.
    const lookFirst = advisory.filter((check) => check.code !== 'history_insufficient');
    if (lookFirst.length && beforePaying) {
      next.after(h('section', { class: 'card finding warning' }, h('h2', {}, 'Look at this before paying'), lookFirst.map((check) => h('p', {}, check.detail))));
    }
    // Closed when the table has nothing to add: everything passed, or the failures are listed above.
    root.append((caseOpen || passedCount === material.length ? collapsible : panel)(`All checks (${passedCount} of ${material.length} passed)`,
      h('p', { class: 'muted' }, `${passedCount} of ${material.length} passed.${advisoryNote}`),
      table(['Check', 'Result', 'What to do', 'Details'], [...checks].sort((a, b) => Number(a.passed) - Number(b.passed)).map((check) => {
        const advisoryCheck = ADVISORY_CHECKS.has(check.code);
        return h('tr', {},
          h('td', {},
            h('div', { style: 'font-weight: 500;' }, humanizeCode(check.code)),
          ),
          h('td', {}, advisoryCheck ? badge('Note', 'neutral') : badge(check.passed ? 'Passed' : 'Failed', check.passed ? 'good' : 'bad')),
          h('td', {}, advisoryCheck || check.passed ? '—' : flagged && check.code !== 'screening_flagged' ? 'Wait for the screening match' : check.code === 'payment_timing' ? 'Wait until it is due' : check.overridable && check.requires_human ? 'A reviewer can accept it' : check.code === 'screening_flagged' ? 'Do not pay. Investigate the match.' : 'Fix it, then run the checks again'),
          h('td', {}, check.detail,
            !check.passed || advisoryCheck ? h('p', { class: 'muted' }, explain('checks', check.code)) : null,
            !check.passed && !advisoryCheck && !(flagged && check.code !== 'screening_flagged') && explainAction('checks', check.code) ? h('p', { class: 'muted' }, explainAction('checks', check.code)) : null),
        );
      })),
    ));
    if (actions.approve && setup?.deployment?.approval === 'off') {
      placeReview(panel('Approvals are turned off',
        h('p', {}, 'Set APPROVAL_TOKEN or single sign-on to let a reviewer decide here.'),
      ));
    } else if (actions.approve && can('approve') && reviewProgress(detail, signedInAs()).mine) {
      placeReview(panel('Reviewer decision', h('p', {}, 'You approved this invoice. A second person has to approve it too.')));
    } else if (actions.approve && can('approve')) {
      const progress = reviewProgress(detail);
      const reviewer = usesOIDC() ? null : field('Reviewer', 'approval-reviewer', 'Your name');
      const note = field('Reason', 'approval-note', 'Why this is fine to pay');
      const boxes = actions.reviewable.map((check) => h('label', { class: 'check' },
        h('input', { type: 'checkbox', value: check.code }),
        h('span', {},
          h('span', { style: 'font-weight: 500;' }, humanizeCode(check.code)),
          h('span', { class: 'muted' }, ` · ${check.detail}`),
        ),
      ));
      const reviewFeedback = h('div', { role: 'status', 'aria-live': 'polite' });
      placeReview(panel('Reviewer decision',
        h('p', { class: 'muted' }, usesOIDC() ? 'Tick each problem you accept and say why. Your name is saved with the decision.' : 'Tick each problem you accept and say why. You need an approval token.'),
        progress.two ? h('p', {}, h('strong', {}, progress.text)) : null,
        !usesOIDC() && !approvalToken() ? h('p', { class: 'warn-text' }, 'Add your approval token under Access keys in the menu.') : null,
        h('div', { class: 'checks' }, boxes), h('div', { class: 'review-fields' }, reviewer?.node, note.node),
        actionButton('Accept and run checks again', async () => {
          if ((reviewer && !reviewer.input.reportValidity()) || !note.input.reportValidity()) return;
          const acknowledged = boxes.filter((box) => box.querySelector('input').checked).map((box) => box.querySelector('input').value);
          if (acknowledged.length !== boxes.length) throw new Error('Tick every problem in the list first.');
          await mutate(`${base}/approval`, { approval: true, body: { ...(reviewer ? { reviewer: reviewer.input.value.trim() } : {}), approved: true, note: note.input.value.trim(), acknowledged_checks: acknowledged, ...shownResult(decision, acknowledged) } });
        }, reviewFeedback, { 'data-action': 'record-approval' }), reviewFeedback,
      ));
    }
    if (detail.rejected && actions.evaluate && setup?.deployment?.approval !== 'off' && can('approve')) {
      const reviewer = usesOIDC() ? null : field('Reviewer', 'reopen-reviewer', 'Your name');
      const note = field('Reason', 'reopen-note', 'What changed since it was rejected');
      const reopenFeedback = h('div', { role: 'status', 'aria-live': 'polite' });
      placeReview(panel('Reopen this invoice',
        h('p', { class: 'muted' }, 'All checks run again. If they pass, the invoice can be paid, also automatically.'),
        !usesOIDC() && !approvalToken() ? h('p', { class: 'warn-text' }, 'Add your approval token under Access keys in the menu first.') : null,
        h('div', { class: 'review-fields' }, reviewer?.node, note.node),
        actionButton('Reopen and run checks', async () => {
          if ((reviewer && !reviewer.input.reportValidity()) || !note.input.reportValidity()) return;
          await mutate(`${base}/reopen`, { approval: true, body: { ...(reviewer ? { reviewer: reviewer.input.value.trim() } : {}), note: note.input.value.trim() } });
        }, reopenFeedback, { 'data-action': 'reopen' }), reopenFeedback,
      ));
    }
    root.append(h('details', { class: 'card' }, h('summary', {}, 'Technical details'),
      h('dl', { class: 'facts' }, h('dt', {}, 'Decision'), h('dd', {}, humanizeCode(decision.action), plainWords('decisions', decision.action)), h('dt', {}, 'Reason'), h('dd', {}, decision.reason),
        h('dt', {}, 'Decided by'), h('dd', {}, `${decision.advisory?.decided_by || 'policy'} · ${decision.advisory?.rationale || 'fixed rules'}`),
        h('dt', {}, 'Hash of the checked data'), h('dd', { title: decision.evidence_hash || '' }, short(decision.evidence_hash)), h('dt', {}, 'Rules version'), h('dd', {}, decision.policy_version), h('dt', {}, 'Checked at'), h('dd', {}, formatTimestamp(decision.evaluated_at))),
      (decision.advisory?.deliberations || []).map((item) => h('p', { class: 'mono' }, `${item.layer} · ${item.model || 'no model'} · ${item.outcome} · prompt ${short(item.prompt_sha256)} · response ${short(item.response_sha256)}`)),
    ));
  }

  if (detail.payment) root.append(panel('Payment',
    h('dl', { class: 'facts' }, h('dt', {}, 'Status'), h('dd', {},
      detail.payment.confirmation_status ? badge(detail.payment.confirmation_status, stateTone(detail.payment.confirmation_status)) : '—',
      detail.payment.simulated ? badge('Simulated', 'warn') : null,
    ),
      h('dt', {}, detail.payment.confirmation_status === 'CONFIRMED' ? 'Paid to' : detail.payment.state === 'FAILED' ? 'Tried to pay' : 'Sending to'), h('dd', { class: 'mono' }, detail.payment.recipient || '—'),
      h('dt', {}, 'Transaction'), h('dd', {}, detail.payment.transaction_hash || '—'), h('dt', {}, 'Booking entry'), h('dd', {}, detail.payment.erp_entry_id || 'Not booked yet'),
      h('dt', {}, 'Booking entry for the fee'), h('dd', {}, detail.payment.erp_fee_entry_id || (detail.payment.erp_fee_status === 'NOT_APPLICABLE' ? 'No fee' : detail.payment.fee_units == null ? 'Not known yet' : 'Not booked yet'))),
  ));
  const verdict = h('div', { role: 'status', 'aria-live': 'polite' });
  if (openCase?.draft) root.append(draftCard(openCase.draft));
  const historyPanel = collapsible('History',
    actionButton('Check history', async () => {
      const result = await api('/audit/verify');
      verdict.replaceChildren(
        result.ok
          ? badge(`No changes found · ${result.checked} entries, ${result.signed} signed`, 'good')
          : h('div', { class: 'card finding critical', style: 'margin-top: 10px; padding: 12px;' },
              h('div', { class: 'finding-head' },
                badge(`Problem with entry #${result.first_broken_id}`, 'bad'),
                result.reason ? h('span', { class: 'finding-code' }, humanizeCode(result.reason)) : null,
              ),
              h('p', { class: 'text-danger', style: 'margin-top: 6px; font-weight: 600; font-size: var(--text-md);' },
                explain('audit', result.reason) || humanizeCode(result.reason) || 'This entry does not pass the check.',
              ),
              plainWords('audit', result.reason),
            ),
      );
    }, verdict, { 'data-action': 'verify-audit' }), verdict,
    table(['When', 'What happened', 'Status', 'Hash', 'Signature'], events.map((event) => h('tr', {}, h('td', {}, formatTimestamp(event.created_at)), h('td', {}, humanizeCode(event.type)), h('td', {}, event.state ? badge(event.state, stateTone(event.state)) : '—'), h('td', { title: event.event_hash || '' }, short(event.event_hash)), h('td', {}, event.signature ? badge('Signed', 'good') : 'Unsigned')))),
  );
  historyPanel.id = 'invoice-history';
  root.append(historyPanel);
}

registerView('invoice', renderInvoice);
