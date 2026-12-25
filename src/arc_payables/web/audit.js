// The audit chain: whether the record still verifies, and where to check one payment's chain.
//
// The mock this view follows drew this screen as an empty state with a verification button. There is
// no global event endpoint behind the console, so the button is real and the per-payment history is
// reached through the invoice it belongs to, rather than being invented here.

import { api, badge, concept, explain, formatTimestamp, h, humanizeCode, lede, nextStep, panel, plainWords, registerView, sectionHeading, statGrid, stateTone, table } from './app.js';

// Everything that has not ended yet: sent, unclear, or paid without a booking. Counted by the server over all
// payments, because this page lists only some of them.
export function openPayments(totals) {
  return (totals.in_flight ?? 0) + (totals.unconfirmed ?? 0) + (totals.settled_not_recorded ?? 0);
}

// The server compares signatures only when a signing key is configured, and says so in its report.
export function signatureNote(result) {
  if (result.signature_anchor !== 'configured_signer') return 'No signing key is set, so the signatures were not checked.';
  return 'Every entry is signed with your key.';
}

async function renderAudit(root) {
  const log = await api('/payments');
  const payments = (log.payments || []).slice(0, 25);

  root.append(
    sectionHeading({
      title: 'History',
    }),
  );

  root.append(
    lede(
      'Every step is logged and signed. The check below finds entries that were edited or removed. ',
      'It cannot tell whether the newest entries were deleted.',
    ),
  );

  const verdict = h('div', { style: 'margin-top:12px' });
  const verify = h(
    'button',
    {
      class: 'btn btn-primary',
      onclick: async (event) => {
        event.target.disabled = true;
        event.target.textContent = 'Checking…';
        try {
          const result = await api('/audit/verify');
          verdict.replaceChildren(
            result.ok
              ? h(
                  'div',
                  {},
                  badge(`No changes found · ${result.checked} entries, ${result.signed} signed`, 'good'),
                  h('p', { class: 'muted', style: 'margin-top:8px' }, signatureNote(result)),
                )
              : h(
                  'div',
                  { class: 'card finding critical', style: 'margin-top:12px' },
                  h(
                    'div',
                    { class: 'finding-head' },
                    badge(`Problem with entry #${result.first_broken_id}`, 'bad'),
                    result.reason ? h('span', { class: 'finding-code' }, result.reason) : null,
                  ),
                  h(
                    'p',
                    { class: 'text-danger', style: 'margin-top:6px; font-weight:600;' },
                    explain('audit', result.reason) || humanizeCode(result.reason) || 'This entry does not pass the check.',
                  ),
                  plainWords('audit', result.reason),
                  nextStep('audit', result.reason),
                ),
          );
        } catch (error) {
          verdict.replaceChildren(h('p', { class: 'error' }, String(error.message)));
        } finally {
          event.target.disabled = false;
          event.target.textContent = 'Check history';
        }
      },
    },
    'Check history',
  );

  root.append(
    panel(
      'Was anything changed?',
      h('p', { class: 'muted' }, 'Checks the history of all invoices and payments.'),
      h('div', { class: 'credentials' }, verify),
      verdict,
    ),
  );

  const totals = log.totals || {};
  const broken = openPayments(totals);
  root.append(
    statGrid([
      { label: 'Paid and booked', value: String(totals.settled ?? 0), icon: 'fileText' },
      { label: 'Payments listed', value: String(payments.length), icon: 'shield', note: log.count > payments.length ? `Of ${log.count}, open ones first` : null },
      {
        label: 'Still open',
        value: String(broken),
        icon: 'alert',
        tone: broken ? 'bad' : 'good',
        note: broken ? 'Not confirmed or not booked' : 'Nothing open',
      },
    ]),
  );

  const rows = payments.map((row) =>
    h(
      'tr',
      {},
      h('td', {}, h('a', { href: `#/invoice/${encodeURIComponent(row.invoice_id)}` }, row.invoice_number)),
      h('td', {}, row.supplier_id),
      h('td', { class: 'date' }, formatTimestamp(row.settled_at || row.confirmed_at)),
      h('td', {}, row.confirmation_status ? badge(row.confirmation_status, stateTone(row.confirmation_status)) : '—', row.simulated ? badge('Simulated', 'warn') : null),
      h(
        'td',
        {},
        row.transaction_hash ? h('span', { class: 'mono' }, row.transaction_hash) : '—',
      ),
      h(
        'td',
        { style: 'text-align:right' },
        h('a', { href: `#/invoice/${row.invoice_id}` }, 'Open'),
      ),
    ),
  );

  root.append(
    panel(
      concept('audit_chain', 'By payment'),
      h(
        'p',
        { class: 'muted' },
        'Open one to see every step.',
      ),
      payments.length
        ? table(['Invoice', 'Supplier', 'Paid at', 'Confirmation', 'Transaction', ''], rows)
        : h('p', { class: 'muted' }, 'No payments yet.'),
    ),
  );
}

registerView('audit', renderAudit);
