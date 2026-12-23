// One decision workspace. UI affordances never replace the server's policy or authorization.
import { actionButton, api, approvalToken, can, collapsible, usesOIDC, badge, concept, confirmPayment, deploymentContext, deploymentLabel, errorPanel, explain, explainAction, formatTimestamp, h, humanizeCode, lede, panel, plainWords, refresh, registerView, sectionHeading, stateTone, table, formatAmount, formatDate } from './app.js';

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
  return {
    blocking, reviewable,
    evaluate: !live,
    approve: !live && detail.decision?.action === 'ESCALATE' && reviewable.length > 0 && blocking.length === 0,
    pay: !live && detail.decision?.action === 'PAY_NOW' && failed.length === 0,
    writeback: detail.payment?.confirmation_status === 'CONFIRMED' && detail.state !== 'ERP_RECORDED',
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
    if (blocked) return 'A reviewer decides here, once the blocking checks are cleared';
    if (!approvable) return 'A reviewer decides, once the rest of this invoice is cleared';
    return approvalOn ? 'A reviewer decides on this page' : 'A reviewer decides, once human approval is turned on';
  }
  if (item.check_code === 'screening_flagged') return 'Nothing to correct. Investigate the match.';
  if (!item.source_id) {
    return item.source_type === 'Treasury balance' ? item.source_type : 'No record found. Create or link one.';
  }
  return h('span', {}, item.source_type, ' ', h('span', { class: 'mono' }, item.source_id));
}

// The case file: what failed, which record to correct and who usually handles it. Nothing here is a
// control. A cleared case is deliberately neutral, because passing checks are not an approval.
function caseCard(caseFile, blocked, approvalOn = true, approvable = true) {
  const open = caseFile.status === 'open';
  const status = open ? 'Open' : caseFile.status === 'cleared' ? 'Checks now pass' : humanizeCode(caseFile.status);
  // When every item is one a reviewer can accept, there is no record to correct.
  // approvable is the console's own approve decision (invoiceActions), the same one that shows the form.
  const allReview = (caseFile.items || []).length > 0 && caseFile.items.every((item) => item.fix === 'human_review');
  const reviewOnly = !blocked && approvable && allReview;
  // A sanctions match is not a record to correct, so nothing here may suggest fixing it and retrying.
  const flagged = (caseFile.items || []).some((item) => item.check_code === 'screening_flagged' && item.fix !== 'human_review');
  // Nor may any other row: whatever else is wrong with the invoice waits for the match.
  const waits = (item) => open && flagged && item.check_code !== 'screening_flagged';
  const lead = open && flagged
    ? 'Do not pay this supplier while the match stands. No approval can clear it. Investigate the match first.'
    : open && caseFile.rejected
    ? 'A reviewer rejected this invoice, so the worker does not check it again. After a correction, a reviewer has to reopen it.'
    : open
    ? allReview && !reviewOnly
      ? 'Each check below is one a reviewer can accept, but this invoice is held for another reason first. Your next action above says what clears it.'
      : reviewOnly
      ? approvalOn
        ? 'This invoice needs a reviewer. Each check below is one a reviewer can accept; nothing needs correcting in the accounting system.'
        : 'Each check below is one a reviewer could accept, but human approval is off in this deployment, so the invoice stays held.'
      : caseFile.last_checked_at
        ? 'Still held after the last check. Correct the records below. The worker rechecks on its next pass.'
        : 'This invoice is held. Correct the records below in the accounting system. The worker rechecks on its next pass.'
    : caseFile.status === 'cleared'
      ? 'The last check found nothing failing. This is not an approval. The invoice continues through the normal payment path and its own checks.'
      : null;
  const events = caseFile.events || [];
  const card = panel(
    'Exception case',
    h(
      'div',
      { class: 'finding-head' },
      badge(status, open ? 'warn' : 'neutral'),
      h('span', { class: 'finding-code' }, caseFile.last_checked_at ? `Rechecked ${formatTimestamp(caseFile.last_checked_at)}` : open && caseFile.rejected ? 'Not rechecked while rejected' : 'Not rechecked by the worker yet'),
    ),
    lead ? h('p', {}, lead) : null,
    table(
      ['Failed check', 'Record to correct', 'Usually handled by'],
      (caseFile.items || []).map((item) =>
        h(
          'tr',
          {},
          h('td', {}, h('div', { style: 'font-weight: 500;' }, humanizeCode(item.check_code)), h('p', { class: 'muted' }, item.detail),
            !waits(item) && explainAction('checks', item.check_code) ? h('p', { class: 'muted' }, explainAction('checks', item.check_code)) : null),
          h('td', {}, waits(item) ? 'Nothing to do while the screening match stands' : caseRecord(item, blocked, approvalOn, approvable)),
          h('td', {}, item.owner_role),
        ),
      ),
    ),
    h('p', { class: 'muted' }, 'A change in the accounting system never approves or waives a check. Each check is evaluated again from scratch.'),
    h(
      'details',
      {},
      h('summary', {}, `Case history (${events.length})`),
      table(
        ['When', 'Event', 'Detail'],
        events.map((event) =>
          h('tr', {}, h('td', {}, formatTimestamp(event.at)), h('td', {}, humanizeCode(event.type)), h('td', {}, event.detail || '—')),
        ),
      ),
    ),
  );
  card.classList.add('finding');
  if (open) card.classList.add('warning');
  return card;
}

// The planner's unsent note to the record owner. Text only: nothing here sends, copies or edits it,
// and the owner named in the text comes from the case, not from the model. A model-off deployment
// says so plainly rather than mentioning a model it never called.
function draftCard(draft) {
  const meta = draft.source === 'model'
    ? `Written by the planner model, then checked by code. Drafted ${formatTimestamp(draft.created_at)}`
    : `Standard text, no model used. Drafted ${formatTimestamp(draft.created_at)}`;
  return panel(
    'Draft message to the record owner',
    h('div', { class: 'finding-head' }, badge('Draft, not sent', 'neutral'), h('span', { class: 'finding-code' }, meta)),
    h('div', { class: 'check' }, h('span', { style: 'min-width:0;overflow-wrap:anywhere' }, draft.text)),
    h('p', { class: 'muted' }, 'Not sent. This system sends this text to no one. Read it against the table above, then copy it into your own channel if it helps. It changes no check, approval or payment.'),
  );
}

// A missing case is nothing to show. Any other failure is reported inside the case's own panel, so
// the rest of the invoice page still renders whatever the case route did. The unsent draft is a
// second card after the case card, only while the case is open.
function casePanel(result, blocked, approvalOn = true, approvable = true) {
  if (result && result.status === 404) return [];
  if (result instanceof Error) return [panel('Exception case', errorPanel(result))];
  const nodes = [caseCard(result, blocked, approvalOn, approvable)];
  if (result.status === 'open' && result.draft) nodes.push(draftCard(result.draft));
  return nodes;
}

// What to do next, in the server's order (service.py _next_actions): a payment that already exists comes
// first, because money that moved needs its ledger entry whatever the checks say now.
function nextActionText(detail, actions, flagged, approval) {
  if (detail.state === 'ERP_RECORDED') return 'Settlement and ledger writeback are complete. You can inspect the entries and verify the history below.';
  if (actions.writeback) return 'The payment settled. Retry only the ledger writeback; this cannot send funds again.';
  // Authorized, no transaction on record, and not going out now. The server knows which of the reasons it is.
  if (actions.reconcile && detail.payment.withheld_reason) return detail.next_actions[0].reason;
  if (actions.reconcile) return 'The payment outcome is uncertain. Reconcile the existing attempt before doing anything else.';
  if (detail.payment && detail.payment.state !== 'FAILED') return 'A payment for this invoice is already under way. The settlement below shows where it stands.';
  if (flagged) return 'Do not pay. Screening flagged this supplier. Investigate the match against the original list; approval cannot override it.';
  if (detail.rejected) return `A reviewer rejected this invoice. It stays rejected until a reviewer reopens it${actions.approve && approval !== 'off' ? ' or approves it' : ''}.`;
  if (actions.blocking.some((check) => check.code === 'erp_link_required')) return 'Link this invoice to its payable in the accounting system, then evaluate it again. Until then nothing can be paid, and approval cannot replace the link.';
  if (actions.blocking.length) return 'Correct the conflicting or missing evidence before payment. Human approval cannot override these blocks.';
  if (actions.pay) return 'Checks passed. Review the exact amount and trusted destination before confirming.';
  if (actions.approve && approval === 'off') return 'Human approval is off in this deployment, so this invoice stays escalated. See Setup: APPROVAL_TOKEN.';
  if (actions.approve) return 'A human must acknowledge the reviewable exceptions. Approval will trigger fresh evaluation, not an immediate payment.';
  return detail.decision ? detail.decision.reason : 'Evaluate the independent evidence first. This action never moves funds.';
}

async function renderInvoice(root, [invoiceId]) {
  if (!invoiceId) { root.append(h('p', { class: 'muted' }, 'Pick an invoice from the payment queue.')); return; }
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
  const mutate = async (path, options = {}) => { await api(path, { method: 'POST', ...options }); await refresh(); };

  root.append(sectionHeading({ title: invoice.invoice_number, trailing: h('a', { class: 'btn', href: '#/queue' }, 'Back to queue') }));
  root.append(h('div', { class: 'invoice-summary card' },
    h('div', {}, badge(detail.state, stateTone(detail.state)), plainWords('states', detail.state), h('p', { class: 'muted' }, `${invoice.supplier_id}${supplier?.name ? ` · ${supplier.name}` : ''} · Due ${formatDate(invoice.due_date)}`)),
    h('div', { class: 'invoice-amount' }, formatAmount(invoice.amount), h('span', { class: 'muted' }, ' USDC')),
  ));
  const stages = h('ol', { class: 'payment-stages', 'aria-label': 'Payment lifecycle' },
    [['Evidence', Boolean(decision)], ['Authorized', Boolean(detail.payment)], ['Settled', detail.payment?.confirmation_status === 'CONFIRMED'], ['Ledger recorded', detail.state === 'ERP_RECORDED']].map(([label, complete]) => h('li', { class: complete ? 'done' : '' }, `${complete ? '✓ ' : ''}${label}`)),
  );
  root.append(stages);
  const caseNodes = casePanel(caseResult, actions.blocking.length > 0, setup?.deployment?.approval !== 'off', actions.approve);
  root.append(...caseNodes);
  const addressesMatch = supplier?.wallet && invoice.invoice_payee_address && supplier.wallet.toLowerCase() === invoice.invoice_payee_address.toLowerCase();
  const addressBadge = !invoice.invoice_payee_address
    ? badge('Not provided on document', 'neutral')
    : addressesMatch
      ? badge('Matches ERP record · Verification passed', 'good')
      : badge('Mismatch ignored · Document address discarded', 'warn');

  // Only the wallet on the supplier record can receive a payment, and the pay control below refuses an
  // unverified one. The copy states that rather than promising a payment the console would refuse.
  const hasWallet = Boolean(supplier?.wallet);
  // Where a payment actually went is in its permit, not in the supplier record, which can change later.
  const paidTo = detail.payment?.recipient || null;
  const destinationReady = hasWallet && Boolean(supplier?.wallet_verified);
  const whereItGoes = hasWallet ? ' A payment would go to the supplier record on the left.' : '';
  const addressNote = !invoice.invoice_payee_address
    ? `No address was printed on the invoice.${whereItGoes}`
    : addressesMatch
      ? 'The invoice prints the same address as the supplier record.'
      : `The invoice prints a different address, which can be a sign of tampering. It is never used.${whereItGoes}`;

  root.append(panel('Where the money would go',
    lede('A payment goes only to the supplier wallet in your accounting system, never to an address printed on the invoice. Whether this invoice is paid at all is decided by the checks.'),
    h('div', { class: 'destination-grid' },
      h('div', { class: 'destination trusted' },
        h('h3', {}, supplier?.fromSnapshot ? 'Payout destination (ERP record at the last evaluation)' : 'Verified payout destination (ERP master record)'),
        h('p', { class: 'mono' }, supplier?.wallet || 'No supplier wallet configured'),
        badge(supplier?.wallet_verified ? 'Active destination · Human verified' : 'Not verified · payment blocked', supplier?.wallet_verified ? 'good' : 'bad'),
        h('p', { class: 'muted', style: 'font-size: var(--text-sm); margin-top: 8px; margin-bottom: 0;' }, detail.payment?.confirmation_status === 'CONFIRMED' ? (paidTo && supplier?.wallet && paidTo.toLowerCase() !== supplier.wallet.toLowerCase() ? (supplier.fromSnapshot ? 'This invoice was paid to a different wallet than the supplier record held at its last evaluation. The settlement below names it.' : 'This invoice was paid to a different wallet than the supplier record shows now. The settlement below names it.') : 'This invoice has been paid. The settlement below names the wallet it went to.') : detail.payment && detail.payment.state !== 'FAILED' ? 'A payment for this invoice is in progress or not yet confirmed. The settlement below shows where it stands.' : destinationReady ? 'If this invoice is paid, the money goes here.' : hasWallet ? 'Not verified in the accounting system. Verify it there: this console pays only a verified wallet.' : 'The supplier record has no wallet, so nothing can be paid to this supplier.'),
      ),
      h('div', { class: 'destination' },
        h('h3', {}, 'Address printed on invoice document'),
        h('p', { class: 'mono' }, invoice.invoice_payee_address || 'Not supplied on document'),
        addressBadge,
        h('p', { class: 'muted', style: 'font-size: var(--text-sm); margin-top: 8px; margin-bottom: 0;' }, addressNote),
      ),
    ),
    h('p', { class: 'guide-note' }, `Linked payable: ${invoice.purchase_invoice_id || 'Not linked'}. Supplier wallet changes must be verified in the accounting system, not on this screen.`),
  ));

  let linkPanel = null;
  // While the supplier is flagged, linking is not the next step, so the form is not offered. A rejected invoice
  // has to be reopened first.
  if (!invoice.purchase_invoice_id && !detail.payment && !detail.rejected && !flagged && can('operate')) {
    const payable = field('ERPNext Purchase Invoice', 'linked-payable', 'Purchase Invoice name');
    const reviewer = usesOIDC() ? null : field('Reviewer', 'link-reviewer', 'Your name');
    linkPanel = panel('Link independent accounting evidence',
      h('p', { class: 'muted' }, usesOIDC() ? 'Linking requires your verified operator identity; the invoice cannot choose its own payable.' : 'A captured invoice is not payable until it matches an accounting payable. Linking requires a human approval token.'),
      h('div', { class: 'review-fields' }, payable.node, reviewer?.node),
      actionButton('Link to ERP payable', async () => {
        if (!payable.input.reportValidity() || (reviewer && !reviewer.input.reportValidity())) return;
        await mutate(`${base}/link`, { approval: true, body: { purchase_invoice_id: payable.input.value.trim(), ...(reviewer ? { reviewer: reviewer.input.value.trim() } : {}) } });
      }, feedback),
    );
  }

  const next = panel('Your next action',
    h('p', { class: 'muted' }, deploymentLabel(setup?.deployment)),
    h('p', {}, nextActionText(detail, actions, flagged, setup?.deployment?.approval)),
  );
  const controls = h('div', { class: 'action-row' });
  if (actions.evaluate && !detail.rejected && can('operate')) controls.append(actionButton(decision ? 'Re-evaluate evidence' : 'Evaluate invoice', () => mutate(`${base}/evaluate`), feedback, { class: !decision ? 'btn-primary' : '', 'data-action': 'evaluate' }));
  if (actions.pay && can('pay')) controls.append(actionButton(setup?.deployment?.payment_provider === 'mock' ? 'Review simulated payment' : 'Review payment', async () => {
    // Re-read the mode at the moment of confirmation. Unknown/missing metadata must fail closed.
    const deployment = await deploymentContext();
    if (!supplier?.wallet || !supplier.wallet_verified) throw new Error('A human-verified supplier destination is required.');
    if (await confirmPayment(invoice, supplier, deployment)) await mutate(`${base}/payment`);
  }, feedback, { class: 'btn-primary', disabled: !supplier?.wallet_verified, 'data-action': 'review-payment' }));
  if (actions.writeback && can('operate')) controls.append(actionButton('Retry ledger writeback', () => mutate(`${base}/payment/erp-writeback`), feedback, { class: 'btn-primary' }));
  if (actions.reconcile && can('pay')) controls.append(actionButton('Reconcile existing payment', () => mutate(`${base}/payment/reconcile`), feedback));
  if (detail.payment) controls.append(h('a', { class: 'btn', href: `#/payments/${encodeURIComponent(invoice.id)}` }, 'Open settlement report'));
  next.append(controls, feedback);
  // What to do comes before the evidence for it: a held invoice can list a dozen checks.
  stages.after(next, ...(linkPanel ? [linkPanel] : []));
  // The approval form answers the case, so it sits directly under it.
  const placeReview = (node) => (caseNodes.at(-1) || linkPanel || next).after(node);

  if (decision) {
    const ADVISORY_CHECKS = new Set(['duplicate_number_other_supplier', 'similar_amount_recent', 'history_insufficient']);
    const checks = decision.policy_checks || [];
    const advisory = checks.filter((check) => ADVISORY_CHECKS.has(check.code));
    const material = checks.filter((check) => !ADVISORY_CHECKS.has(check.code));
    const advisoryNote = advisory.length
      ? ` ${advisory.length} advisory note${advisory.length === 1 ? '' : 's'} ${advisory.length === 1 ? 'does' : 'do'} not change the decision.`
      : '';
    // While a case is open, its table above is the one list of what failed and who fixes it, so the
    // full evidence starts closed instead of listing every failure a second time.
    const caseOpen = caseResult && !(caseResult instanceof Error) && caseResult.status === 'open' && (caseResult.items || []).length > 0;
    const passedCount = material.filter((check) => check.passed).length;
    // The case lists only what someone has to fix; a check that failed for another reason (an invoice
    // that is not due yet) is shown here, so closing the full table hides nothing that still fails.
    if (caseOpen) {
      const inCase = new Set((caseResult.items || []).map((item) => item.check_code));
      const alsoFailing = material.filter((check) => !check.passed && !inCase.has(check.code));
      if (alsoFailing.length) {
        root.append(panel('Also failing',
          table(['Check', 'Evidence'], alsoFailing.map((check) => h('tr', {},
            h('td', {}, h('div', { style: 'font-weight: 500;' }, humanizeCode(check.code))),
            h('td', {}, check.detail, explainAction('checks', check.code) ? h('p', { class: 'muted' }, explainAction('checks', check.code)) : null),
          ))),
        ));
      }
    }
    root.append((caseOpen ? collapsible : panel)(caseOpen ? `All evidence checks · ${passedCount}/${material.length} passed` : 'Evidence checks',
      h('p', { class: 'muted' }, `${passedCount}/${material.length} checks passed. Blocking evidence and reviewable exceptions are different decisions.${advisoryNote}`),
      table(['Check', 'Result', 'What you can do', 'Evidence'], [...checks].sort((a, b) => Number(a.passed) - Number(b.passed)).map((check) => {
        const advisoryCheck = ADVISORY_CHECKS.has(check.code);
        return h('tr', {},
          h('td', {},
            h('div', { style: 'font-weight: 500;' }, humanizeCode(check.code)),
          ),
          h('td', {}, advisoryCheck ? badge('Noted', 'neutral') : badge(check.passed ? 'Passed' : 'Failed', check.passed ? 'good' : 'bad')),
          h('td', {}, advisoryCheck ? 'Nothing required. Does not change the decision.' : check.passed ? 'Nothing needed' : flagged && check.code !== 'screening_flagged' ? 'Nothing while the screening match stands' : check.code === 'payment_timing' ? 'Nothing to correct · not due yet' : check.overridable && check.requires_human ? 'Human review permitted' : check.code === 'screening_flagged' ? 'Do not pay · investigate the match' : 'Correct evidence · no override'),
          h('td', {}, check.detail,
            !check.passed || advisoryCheck ? h('p', { class: 'muted' }, explain('checks', check.code)) : null,
            !check.passed && !advisoryCheck && !(flagged && check.code !== 'screening_flagged') && explainAction('checks', check.code) ? h('p', { class: 'muted' }, explainAction('checks', check.code)) : null),
        );
      })),
    ));
    if (actions.approve && setup?.deployment?.approval === 'off') {
      placeReview(panel('Human approval is off',
        h('p', {}, 'A reviewer could accept these exceptions, but this deployment has no approval credential, so the console does not offer the form. Set APPROVAL_TOKEN, or sign approvers in with OIDC, to turn approval on.'),
      ));
    } else if (actions.approve && can('approve')) {
      const reviewer = usesOIDC() ? null : field('Reviewer', 'approval-reviewer', 'Your name');
      const note = field('Decision note', 'approval-note', 'Why these exceptions are acceptable');
      const boxes = actions.reviewable.map((check) => h('label', { class: 'check' },
        h('input', { type: 'checkbox', value: check.code }),
        h('span', {},
          h('span', { style: 'font-weight: 500;' }, humanizeCode(check.code)),
          h('span', { class: 'muted' }, ` · ${check.detail}`),
        ),
      ));
      const reviewFeedback = h('div', { role: 'status', 'aria-live': 'polite' });
      placeReview(panel('Acknowledge reviewable exceptions',
        h('p', { class: 'muted' }, usesOIDC() ? 'Your verified approver identity will be recorded. Acknowledge every listed exception; amount and destination cannot change.' : 'A separate approval token is required. Acknowledge every listed exception and explain your judgement. Amount and destination cannot change.'),
        !usesOIDC() && !approvalToken() ? h('p', { class: 'warn-text' }, 'Add your approval token in the navigation credentials section. Do not paste it into a decision note.') : null,
        h('div', { class: 'checks' }, boxes), h('div', { class: 'review-fields' }, reviewer?.node, note.node),
        actionButton('Record approval & re-evaluate', async () => {
          if ((reviewer && !reviewer.input.reportValidity()) || !note.input.reportValidity()) return;
          const acknowledged = boxes.filter((box) => box.querySelector('input').checked).map((box) => box.querySelector('input').value);
          if (acknowledged.length !== boxes.length) throw new Error('Acknowledge every listed exception before recording approval.');
          await mutate(`${base}/approval`, { approval: true, body: { ...(reviewer ? { reviewer: reviewer.input.value.trim() } : {}), approved: true, note: note.input.value.trim(), acknowledged_checks: acknowledged } });
        }, reviewFeedback, { 'data-action': 'record-approval' }), reviewFeedback,
      ));
    }
    if (detail.rejected && actions.evaluate && setup?.deployment?.approval !== 'off' && can('approve')) {
      const reviewer = usesOIDC() ? null : field('Reviewer', 'reopen-reviewer', 'Your name');
      const note = field('Reason', 'reopen-note', 'What changed since it was rejected');
      const reopenFeedback = h('div', { role: 'status', 'aria-live': 'polite' });
      placeReview(panel('Reopen this invoice',
        h('p', { class: 'muted' }, 'This takes the rejection back and runs every check again. It accepts no exception, but if every check passes the invoice can be paid, also by automatic payments.'),
        !usesOIDC() && !approvalToken() ? h('p', { class: 'warn-text' }, 'Add your approval token in the navigation credentials section first.') : null,
        h('div', { class: 'review-fields' }, reviewer?.node, note.node),
        actionButton('Reopen & re-evaluate', async () => {
          if ((reviewer && !reviewer.input.reportValidity()) || !note.input.reportValidity()) return;
          await mutate(`${base}/reopen`, { approval: true, body: { ...(reviewer ? { reviewer: reviewer.input.value.trim() } : {}), note: note.input.value.trim() } });
        }, reopenFeedback, { 'data-action': 'reopen' }), reopenFeedback,
      ));
    }
    root.append(h('details', { class: 'card' }, h('summary', {}, 'Automated decision evaluation'),
      h('dl', { class: 'facts' }, h('dt', {}, 'Decision'), h('dd', {}, humanizeCode(decision.action), plainWords('decisions', decision.action)), h('dt', {}, 'Reason'), h('dd', {}, decision.reason),
        h('dt', {}, 'Layer'), h('dd', {}, `${decision.advisory?.decided_by || 'policy'} · ${decision.advisory?.rationale || 'Deterministic checks are authoritative.'}`),
        h('dt', {}, 'Evidence hash'), h('dd', { title: decision.evidence_hash || '' }, short(decision.evidence_hash)), h('dt', {}, 'Policy version'), h('dd', {}, decision.policy_version), h('dt', {}, 'Evaluated at'), h('dd', {}, formatTimestamp(decision.evaluated_at))),
      (decision.advisory?.deliberations || []).map((item) => h('p', { class: 'mono' }, `${item.layer} · ${item.model || 'no model'} · ${item.outcome} · prompt ${short(item.prompt_sha256)} · response ${short(item.response_sha256)}`)),
    ));
  }

  if (detail.payment) root.append(panel('Settlement & accounting entries',
    h('dl', { class: 'facts' }, h('dt', {}, 'Settlement'), h('dd', {},
      detail.payment.confirmation_status ? badge(detail.payment.confirmation_status, stateTone(detail.payment.confirmation_status)) : '—',
      setup?.deployment?.payment_provider === 'mock' ? badge('Simulated', 'warn') : null,
    ),
      h('dt', {}, detail.payment.confirmation_status === 'CONFIRMED' ? 'Paid to' : detail.payment.state === 'FAILED' ? 'Attempted to' : 'Sending to'), h('dd', { class: 'mono' }, detail.payment.recipient || '—'),
      h('dt', {}, 'Transaction'), h('dd', {}, detail.payment.transaction_hash || '—'), h('dt', {}, 'Payment Entry'), h('dd', {}, detail.payment.erp_entry_id || 'Not recorded yet'),
      h('dt', {}, 'Fee Entry'), h('dd', {}, detail.payment.erp_fee_entry_id || (detail.payment.erp_fee_status === 'NOT_APPLICABLE' ? 'No fee to record' : detail.payment.fee_units == null ? 'Not known yet' : 'Not recorded yet'))),
  ));
  const verdict = h('div', { role: 'status', 'aria-live': 'polite' });
  root.append(panel(concept('audit_chain', 'Verifiable history'),
    actionButton('Verify audit chain', async () => {
      const result = await api('/audit/verify');
      verdict.replaceChildren(
        result.ok
          ? badge(`Intact · ${result.checked} entries · ${result.signed} signed`, 'good')
          : h('div', { class: 'card finding critical', style: 'margin-top: 10px; padding: 12px;' },
              h('div', { class: 'finding-head' },
                badge(`Integrity failure · Entry #${result.first_broken_id}`, 'bad'),
                result.reason ? h('span', { class: 'finding-code' }, humanizeCode(result.reason)) : null,
              ),
              h('p', { class: 'text-danger', style: 'margin-top: 6px; font-weight: 600; font-size: var(--text-md);' },
                explain('audit', result.reason) || humanizeCode(result.reason) || 'The audit chain did not verify.',
              ),
              plainWords('audit', result.reason),
            ),
      );
    }, verdict, { 'data-action': 'verify-audit' }), verdict,
    table(['When', 'Event', 'State', 'Entry hash', 'Signature'], events.map((event) => h('tr', {}, h('td', {}, formatTimestamp(event.created_at)), h('td', {}, humanizeCode(event.type)), h('td', {}, event.state ? badge(event.state, stateTone(event.state)) : '—'), h('td', { title: event.event_hash || '' }, short(event.event_hash)), h('td', {}, event.signature ? badge('Signed', 'good') : 'Unsigned')))),
  ));
}

registerView('invoice', renderInvoice);
