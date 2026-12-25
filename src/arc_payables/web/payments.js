// The settlement log, and the lookup for one payment.
//
// This is the screen for the question asked after the fact: did this payment succeed, and if not,
// why. A row links to the invoice for the deep evidence, and the lookup accepts whatever an operator
// is holding, which is usually a transaction hash from a block explorer.

import { actionButton, api, apiKey, badge, can, concept, explain, formatAmount, h, humanizeCode, lede, nextStep, panel, plainWords, registerView, sectionHeading, statGrid, stateTone, table, formatTimestamp, money } from './app.js';

// Every recorded payment compared with the guard's own settlement log. Reads the chain and signs or
// sends nothing. Absence is only proof when the search began at block 0, so the coverage is shown.
export function comparedNote(status) {
  if (!status) return null;
  if (status.unknown_payments) {
    const one = status.unknown_payments === 1;
    return h('p', {}, badge(`${status.unknown_payments} ${one ? 'payment' : 'payments'} this app doesn't know`, 'bad'),
      ` Press "Compare now" to see ${one ? 'it' : 'them'}.`);
  }
  if (!status.compared_through) return null;
  const until = formatTimestamp(status.compared_through);
  return h('p', { class: 'muted' }, status.caught_up
    ? `Compared up to ${until}. No unknown payments.`
    : `Compared up to ${until} so far. Older payments are still being read, a bit more with every automatic run.`);
}

function reconciliationPanel(status) {
  const feedback = h('div', { role: 'status', 'aria-live': 'polite' });
  const resultHost = h('div', {});
  const run = actionButton('Compare now', async () => {
    const report = await api('/reconciliation/run', { method: 'POST' });
    resultHost.replaceChildren(...reconciliationResult(report));
  }, feedback, { class: 'btn-primary' });
  return panel(
    'Compare with the blockchain',
    lede(
      'Checks that every payment listed here exists on the blockchain, and the other way round. Run it before you close a month.',
    ),
    comparedNote(status),
    can('operate')
      ? h('div', { class: 'credentials' }, run)
      : h('p', { class: 'muted' }, 'Only operators can run this.'),
    feedback,
    resultHost,
  );
}

export function reconciliationResult(report) {
  const coverage = report.coverage || {};
  const fromBlock = coverage.complete_from_block;
  // After a failed read nothing was compared, and a count of 0 would look like a result.
  const count = (value) => (coverage.error ? 'not compared' : String(value));
  const searched = coverage.error
    ? 'the blockchain could not be read, try again in a minute'
    : fromBlock === 0
      ? 'the whole blockchain history'
      : coverage.compared_through
        ? `everything up to ${formatTimestamp(coverage.compared_through)}${coverage.newest_read === false ? '. The blockchain did not answer for the rest, try again in a minute' : ' and the newest day. The rest follows with the automatic runs, or press the button again'}`
        : 'only part of the blockchain history, so a missing payment may still exist';
  const summary = report.blocking
    ? badge(`${report.blocking} ${report.blocking === 1 ? 'problem' : 'problems'}`, 'bad')
    : report.review
      ? badge(`${report.review} to look at`, 'warn')
      : badge('Everything matches', 'good');
  const facts = h(
    'dl',
    { class: 'facts' },
    h('dt', {}, 'Provider'), h('dd', {}, coverage.provider || '—'),
    h('dt', {}, 'Contract'), h('dd', { class: 'mono' }, coverage.guard_address || '—'),
    h('dt', {}, 'Payments here'), h('dd', {}, count(report.records)),
    h('dt', {}, 'Payments on the blockchain'), h('dd', {}, count(report.observations)),
    h('dt', {}, 'Searched'), h('dd', {}, searched),
  );
  const findingRows = (report.findings || []).map((item) =>
    h(
      'tr',
      {},
      h('td', {}, badge(item.severity, item.severity === 'blocking' ? 'bad' : 'warn')),
      h('td', {}, humanizeCode(item.kind)),
      h('td', {}, item.detail),
      h('td', {}, item.invoice_id ? h('a', { href: `#/payments/${encodeURIComponent(item.invoice_id)}` }, 'Open') : '—'),
      h(
        'td',
        {},
        item.transaction_hash
          ? h('span', {}, item.simulated ? badge('Simulated', 'warn') : null, h('span', { class: 'mono' }, item.transaction_hash))
          : '—',
      ),
    ),
  );
  return [
    h('p', {}, summary, h('span', { class: 'muted' }, report.blocking && report.review ? ` ${report.review} more to look at` : '')),
    facts,
    findingRows.length
      ? table(['Severity', 'Problem', 'Details', 'Payment', 'Transaction'], findingRows)
      : h('p', { class: 'muted' }, 'No differences found.'),
  ];
}

// An outcome that asks something of a person gets the next move beside it; a settled one does not.
const PROBLEM_OUTCOMES = ['settled_not_recorded', 'unconfirmed', 'failed', 'rejected'];

function outcomeWords(code) {
  return PROBLEM_OUTCOMES.includes(code) ? nextStep('outcomes', code) : null;
}

function outcomeTone(item) {
  if (!item) return '';
  if (item.success) return 'good';
  if (item.code === 'not_attempted' || item.code === 'in_flight') return 'warn';
  return 'bad';
}

function outcomeBadge(item) {
  return badge(humanizeCode(item.code), outcomeTone(item));
}

function filters(state, onPick) {
  const options = [
    ['all', 'All'],
    ['settled', 'Paid and booked'],
    ['unrecorded', 'Paid, not booked yet'],
    ['unconfirmed', 'Unclear'],
    ['failed', 'Failed'],
  ];
  return h(
    'div',
    { class: 'tabs', role: 'group', 'aria-label': 'Filter payments' },
    options.map(([key, label]) =>
      h(
        'button',
        { onclick: () => onPick(key), 'aria-pressed': state === key },
        label,
      ),
    ),
  );
}

function keep(row, filter) {
  if (filter === 'all') return true;
  if (filter === 'settled') return row.outcome.code === 'settled_and_recorded';
  if (filter === 'unrecorded') return row.outcome.code === 'settled_not_recorded';
  if (filter === 'unconfirmed') return row.outcome.code === 'unconfirmed';
  if (filter === 'failed') return ['failed', 'rejected'].includes(row.outcome.code);
  return true;
}

function reportPanels(report, { found = true } = {}) {
  const panels = [];
  const settlement = report.settlement || {};
  const authorization = report.authorization || {};
  const ledger = report.ledger || {};

  panels.push(
    panel(
      'Result',
      h('p', {}, outcomeBadge(report.outcome)),
      plainWords('outcomes', report.outcome.code, settlement.simulated),
      report.replaced ? laterAttempt(report.invoice.id) : null,
      report.outcome.reason ? h('p', { class: 'muted' }, `Reason: ${report.outcome.reason}`) : null,
      h(
        'dl',
        { class: 'facts' },
        found ? [h('dt', {}, 'Found by'), h('dd', {}, `${humanizeCode(report.reference.matched_by)} · ${report.reference.value}`)] : null,
        h('dt', {}, 'Invoice'),
        h('dd', {}, h('a', { href: `#/invoice/${report.invoice.id}` }, report.invoice.invoice_number)),
        h('dt', {}, 'Amount'),
        h('dd', {}, money(settlement.amount_usdc)),
        h('dt', {}, 'Paid to'),
        h('dd', {}, settlement.recipient || '—'),
        h('dt', {}, 'Paid from'),
        h('dd', {}, settlement.payer || '—'),
      ),
    ),
  );

  panels.push(
    panel(
      'Payment',
      h(
        'dl',
        { class: 'facts' },
        h('dt', {}, 'Status'),
        h('dd', {},
          settlement.confirmation_status ? badge(settlement.confirmation_status, stateTone(settlement.confirmation_status)) : '—',
          settlement.simulated ? badge('Simulated', 'warn') : null,
          plainWords('confirmations', settlement.confirmation_status, settlement.simulated),
        ),
        h('dt', {}, concept('network_fee', 'Network fee')),
        h('dd', {}, money(settlement.fee_usdc)),
        h('dt', {}, 'Paid at'),
        h('dd', {}, formatTimestamp(settlement.settled_at)),
        h('dt', {}, 'Transaction'),
        h(
          'dd',
          {},
          // Only an https link is rendered. The server builds this from a fixed explorer base, but a
          // link whose href arrives from the API is worth a scheme check rather than trust: a
          // javascript: URL there would execute on click. The hash is shown regardless.
          settlement.explorer_url && String(settlement.explorer_url).startsWith('https://')
            ? h('a', { href: settlement.explorer_url, target: '_blank', rel: 'noreferrer' }, settlement.transaction_hash)
            : settlement.transaction_hash || '—',
        ),
      ),
    ),
  );

  panels.push(
    panel(
      'Authorization',
      h('p', { class: 'muted' }, 'The signed permission for this one payment.'),
      plainWords('guard', 'permit'),
      h(
        'dl',
        { class: 'facts' },
        h('dt', {}, 'Permit'),
        h('dd', {}, authorization.permit_id || '—'),
        h('dt', {}, 'Hash of the checked data'),
        h('dd', {}, authorization.evidence_hash || '—'),
        h('dt', {}, 'Expires at'),
        h('dd', {}, authorization.expires_at === undefined || authorization.expires_at === null ? '—' : String(authorization.expires_at)),
        h('dt', {}, 'Signature'),
        h(
          'dd',
          {},
          authorization.signature_verified === true
            ? badge('Valid', 'good')
            : authorization.signature_verified === false
              ? badge('Not valid', 'bad')
              : '—',
        ),
        h('dt', {}, 'Signed by'),
        h('dd', {}, authorization.signer_address || '—'),
      ),
      authorization.signature_note ? h('p', { class: 'muted' }, authorization.signature_note) : null,
    ),
  );

  panels.push(
    panel(
      concept('ledger', 'Booking in accounting'),
      h('p', { class: 'muted' }, 'A payment is booked after it is sent. Trying the booking again never pays twice.'),
      h(
        'dl',
        { class: 'facts' },
        h('dt', {}, 'Status'),
        h('dd', {}, ledger.status ? humanizeCode(ledger.status) : '—'),
        h('dt', {}, 'Fee'),
        h('dd', {}, ledger.fee_status ? humanizeCode(ledger.fee_status) : '—'),
        h('dt', {}, 'Payment entry'),
        h('dd', {}, ledger.payment_entry || '—'),
        h('dt', {}, 'Fee entry'),
        h('dd', {}, ledger.fee_entry || '—'),
        h('dt', {}, 'Attempts'),
        h('dd', {}, String(ledger.attempts === null || ledger.attempts === undefined ? '—' : ledger.attempts)),
        h('dt', {}, 'Next attempt'),
        h('dd', {}, formatTimestamp(ledger.next_attempt_at)),
        h('dt', {}, 'Error'),
        h(
          'dd',
          {},
          ledger.error_code || '—',
          plainWords('writeback', ledger.error_code),
          nextStep('writeback', ledger.error_code),
        ),
      ),
    ),
  );

  const verifyOut = h('div', {});
  const verifyButton = h(
    'button',
    {
      onclick: async (event) => {
        event.target.disabled = true;
        event.target.textContent = 'Checking…';
        try {
          const outcome = await api(`/payments/${encodeURIComponent(report.reference.value)}/verify`, { method: 'POST' });
          if (!outcome.checked) {
            verifyOut.replaceChildren(h('p', { class: 'warn-text' }, `Not checked: ${outcome.detail}`));
          } else {
            verifyOut.replaceChildren(
              table(
                ['Question', 'Answer'],
                [
                  h('tr', {}, h('td', {}, 'Payment provider says'), h('td', {}, outcome.detail)),
                  h('tr', {}, h('td', {}, 'Same as here'), h('td', {}, outcome.agrees_with_record ? badge('yes', 'good') : badge('no', 'bad'))),
                  // The two figures are different scopes: everything we absorbed across every
                  // on-chain operation, against the single operation the provider was asked about.
                  // Labelling them is what stops a total and a share from looking like a conflict.
                  h('tr', {}, h('td', {}, 'Fee booked in total'), h('td', {}, String(outcome.fee_units_recorded ?? '—'))),
                  h('tr', {}, h('td', {}, `Fee for this step now (${humanizeCode(outcome.fee_stage_compared) || 'Payment'})`), h('td', {}, String(outcome.fee_units_reported_now ?? '—'))),
                  h('tr', {}, h('td', {}, 'Fee for this step as saved here'), h('td', {}, String(outcome.fee_units_recorded_for_stage ?? '—'))),
                  h('tr', {}, h('td', {}, 'Fees match'), h('td', {}, outcome.fee_agrees === null ? '—' : outcome.fee_agrees ? badge('yes', 'good') : badge('no', 'bad'))),
                ],
              ),
            );
          }
        } catch (error) {
          verifyOut.replaceChildren(h('p', { class: 'error' }, String(error.message)));
        } finally {
          event.target.disabled = false;
          event.target.textContent = 'Check again';
        }
      },
    },
    'Check again',
  );
  panels.push(
    panel(
      'Check with the provider',
      h('p', { class: 'muted' }, 'Asks the payment provider and the blockchain whether this payment still looks the same there.'),
      h('div', { class: 'credentials' }, verifyButton),
      verifyOut,
    ),
  );

  panels.push(
    panel(
      concept('audit_chain', 'History'),
      h(
        'p',
        {},
        report.audit.ok
          ? badge(`No changes found · ${report.audit.entries} entries`, 'good')
          : badge(`Problem in the history: ${explain('audit', report.audit.reason) || humanizeCode(report.audit.reason)}`, 'bad'),
      ),
      table(
        ['When', 'What happened', 'Status', 'Why', 'Hash'],
        (report.timeline || []).map((event) => {
          const rawWhen = event.when;
          const timestamp = typeof rawWhen === 'number' || /^\d{10}$/.test(String(rawWhen))
            ? new Date(Number(rawWhen) * 1000).toISOString()
            : rawWhen;
          return h(
            'tr',
            {},
            h('td', {}, formatTimestamp(timestamp)),
            h('td', {}, humanizeCode(event.event)),
            h('td', {}, humanizeCode(event.state)),
            h('td', { class: 'muted' }, event.explanation || ''),
            h('td', {}, (event.entry_hash || '').slice(0, 18)),
          );
        }),
      ),
    ),
  );
  return panels;
}

// Without this, an old failure reads as if the supplier was never paid.
function laterAttempt(invoiceId) {
  return h('p', { class: 'muted' }, 'There was a later attempt. ', h('a', { href: `#/payments/${encodeURIComponent(invoiceId)}` }, 'See it'));
}

// One status per row. The wallet, the transaction and the booking are on the payment's own page. The link
// uses the payment's id, because an attempt that was replaced shares its invoice with the later one.
export function paymentRow(row) {
  return h(
    'tr',
    {},
    h('td', { class: 'ref' }, h('a', { href: `#/invoice/${row.invoice_id}` }, row.invoice_number)),
    h('td', {}, row.supplier_id),
    h('td', { class: 'num' }, money(row.amount_usdc)),
    h('td', { class: 'num' }, row.fee_usdc ? money(row.fee_usdc) : '—'),
    h('td', {}, outcomeBadge(row.outcome), row.simulated ? badge('Simulated', 'warn') : null, row.replaced ? laterAttempt(row.invoice_id) : outcomeWords(row.outcome.code)),
    h('td', {}, h('a', { class: 'btn', href: `#/payments/${encodeURIComponent(row.payment_id || row.invoice_id)}`, 'aria-label': `Details of the payment for ${row.invoice_number}` }, 'Details')),
  );
}

// Two suppliers can use the same invoice number. Then the reader picks the invoice instead of getting the first one.
export function lookupProblem(error) {
  const matches = error.detail?.matches;
  if (!matches) return [h('p', { class: 'error', role: 'alert' }, String(error.message))];
  return [
    h('p', { role: 'status' }, String(error.message)),
    table(['Supplier', 'Amount', 'Status', ''], matches.map((match) => h(
      'tr',
      {},
      h('td', {}, match.supplier_id),
      h('td', { class: 'num' }, `${formatAmount(match.amount)} ${match.currency}`),
      h('td', {}, outcomeBadge(match.outcome)),
      h('td', {}, h('a', { class: 'btn', href: `#/payments/${encodeURIComponent(match.invoice_id)}`, 'aria-label': `Details of the payment to ${match.supplier_id}` }, 'Details')),
    ))),
  ];
}

async function renderPayment(root, reference) {
  const crumbs = (name) => h('p', { class: 'crumbs' }, h('a', { href: '#/payments' }, 'Payments'), ` / ${name}`);
  try {
    const report = await api(`/payments/${encodeURIComponent(reference)}`);
    root.append(crumbs(report.invoice.invoice_number), ...reportPanels(report, { found: false }));
  } catch (error) {
    root.append(crumbs(reference), ...lookupProblem(error));
  }
}

async function renderPayments(root, [reference] = []) {
  if (reference) return renderPayment(root, decodeURIComponent(reference));
  const log = await api('/payments');
  const exportFeedback = h('div', { role: 'status', 'aria-live': 'polite' });
  const exportCSV = actionButton('Export CSV', async () => {
    const headers = { Accept: 'text/csv' };
    if (apiKey()) headers['X-API-Key'] = apiKey();
    const response = await fetch('/payments/export', { headers });
    if (!response.ok) throw new Error(`Export failed (HTTP ${response.status}). Try again.`);
    const url = URL.createObjectURL(await response.blob());
    const link = h('a', { href: url, download: 'arc-payables-settlements.csv' });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    exportFeedback.replaceChildren(h('p', { class: 'muted' }, 'CSV downloaded.'));
  }, exportFeedback);
  root.append(sectionHeading({ title: 'Payments', trailing: exportCSV }), exportFeedback);
  const totals = log.totals || {};
  let filter = 'all';
  const tableHost = h('div', { class: 'table-host' });

  const paint = () => {
    const rows = (log.payments || []).filter((row) => keep(row, filter)).map(paymentRow);
    tableHost.replaceChildren(table(['Invoice', 'Supplier', 'Amount', concept('network_fee', 'Fee'), 'Status', ''], rows));
  };

  root.append(
    statGrid([
      { label: 'Paid', value: String(totals.value_usdc ?? '—'), unit: 'USDC' },
      { label: 'Network fees', value: String(totals.fees_usdc ?? '—'), unit: 'USDC', concept: 'network_fee' },
      { label: 'Paid and booked', value: String(totals.settled ?? 0) },
      { label: 'Needs attention', value: String((totals.settled_not_recorded ?? 0) + (totals.unconfirmed ?? 0) + (totals.failed ?? 0)), tone: ((totals.settled_not_recorded ?? 0) + (totals.unconfirmed ?? 0) + (totals.failed ?? 0)) > 0 ? 'bad' : 'good' },
    ]),
  );

  const filterHost = h('div', {});
  root.append(
    panel(
      'All payments',
      ...((log.payments || []).length
        ? [h('p', { class: 'muted' }, log.count > log.payments.length ? `Shows ${log.payments.length} of ${log.count} payments, open and failed ones first.` : 'Includes failed payments.'), filterHost, tableHost]
        : [h('p', { class: 'muted' }, 'No payments yet.')]),
    ),
  );

  root.append(reconciliationPanel(await api('/reconciliation/status').catch(() => null)));

  const lookupInput = h('input', { 'aria-label': 'Payment reference', placeholder: 'Invoice number or transaction hash' });
  const reportHost = h('div', { class: 'report' });
  const lookup = h(
    'button',
    {
      onclick: async (event) => {
        const reference = lookupInput.value.trim();
        if (!reference) return;
        event.target.disabled = true;
        try {
          const report = await api(`/payments/${encodeURIComponent(reference)}`);
          reportHost.replaceChildren(...reportPanels(report));
        } catch (error) {
          reportHost.replaceChildren(...lookupProblem(error));
        } finally {
          event.target.disabled = false;
        }
      },
    },
    'Find',
  );
  lookupInput.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') lookup.click();
  });

  root.append(
    panel(
      'Find a payment',
      lede(
        'Shows its status, its booking and its history.',
      ),
      h('div', { class: 'credentials' }, lookupInput, lookup),
      reportHost,
    ),
  );

  const paintFilters = () => {
    filterHost.replaceChildren(
      filters(filter, (next) => {
        filter = next;
        paintFilters();
        paint();
      }),
    );
  };

  paintFilters();
  paint();
}

registerView('payments', renderPayments);
