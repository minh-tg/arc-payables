// What needs a person. Read-only: the work waiting on a human and the alerts the last pass raised,
// taken from the same snapshot the metrics are rendered from, so the two cannot disagree.

import { api, badge, concept, h, humanizeCode, lede, nextStep, panel, plainWords, registerView, sectionHeading, statGrid, table, formatDate, money } from './app.js';

function tone(severity) {
  if (severity === 'critical') return 'bad';
  if (severity === 'warning') return 'warn';
  return '';
}

// What this invoice needs corrected, from its case. A record to correct and a review to acknowledge
// are different work, so they are counted apart, and only a cleared case carries its status word.
function caseCell(row) {
  const summary = row.case;
  if (!summary) return '—';
  const parts = [];
  if (summary.screening_matches) return h('span', {}, 'Do not pay: screening match');
  if (summary.source_fixes) parts.push(`${summary.source_fixes} record${summary.source_fixes === 1 ? '' : 's'}`);
  if (summary.reviews) parts.push(`${summary.reviews} review${summary.reviews === 1 ? '' : 's'}`);
  return h(
    'span',
    {},
    parts.length ? parts.join(', ') : '—',
    summary.status === 'cleared' ? ' ' : null,
    summary.status === 'cleared' ? badge('Checks now pass', 'neutral') : null,
  );
}

// The shape of an item's detail depends on the code, so only the shapes that exist are rendered.
function detailTable(item) {
  const detail = item.detail || {};
  if (detail.invoices) {
    return table(
      ['Invoice', 'Supplier', 'Amount', 'Due', 'To fix', 'Action'],
      detail.invoices.map((row) =>
        h(
          'tr',
          {},
          h('td', {}, h('a', { href: `#/invoice/${encodeURIComponent(row.invoice_id)}` }, row.invoice_number)),
          h('td', {}, row.supplier_id),
          h('td', { class: 'num' }, money(row.amount_usdc)),
          h('td', { title: row.due_date || null }, formatDate(row.due_date)),
          h('td', {}, caseCell(row)),
          h('td', {}, h('a', { class: 'btn', href: `#/invoice/${encodeURIComponent(row.invoice_id)}` }, 'Review evidence')),
        ),
      ),
    );
  }
  if (detail.payments) {
    return table(
      ['Invoice', 'Transaction', 'Ledger', 'Attempts', 'Error', 'Action'],
      detail.payments.map((row) =>
        h(
          'tr',
          {},
          h('td', {}, h('a', { href: `#/invoice/${encodeURIComponent(row.invoice_id)}` }, row.invoice_number)),
          h('td', {}, row.transaction_hash ? h('span', { class: 'mono' }, row.transaction_hash, row.simulated ? ' ' : null, row.simulated ? badge('Simulated', 'warn') : null) : '—'),
          h('td', {}, row.erp_status || '—'),
          h('td', { class: 'num' }, String(row.erp_attempts || 0)),
          h('td', {}, row.erp_error_code || '—', plainWords('writeback', row.erp_error_code)),
          h('td', {}, h('a', { class: 'btn', href: `#/invoice/${encodeURIComponent(row.invoice_id)}` }, 'Resolve safely')),
        ),
      ),
    );
  }
  return null;
}

async function renderAttention(root) {
  const data = await api('/attention');
  root.append(sectionHeading({ title: 'Exceptions', count: (data.items || []).length }));

  const kpis = statGrid([
    { label: 'Treasury', value: String(data.treasury_usdc ?? '—'), unit: 'USDC', concept: 'treasury' },
    data.critical === 0 && data.warning === 0
      ? { label: 'Needs you', value: '0', unit: 'items', tone: 'good' }
      : { label: 'Needs you', value: String(data.critical + data.warning), unit: (data.critical + data.warning) === 1 ? 'item' : 'items' },
    { label: 'Critical', value: String(data.critical), unit: data.critical === 1 ? 'item' : 'items', tone: data.critical > 0 ? 'bad' : undefined },
    { label: 'Warning', value: String(data.warning), unit: data.warning === 1 ? 'item' : 'items', tone: data.warning > 0 ? 'warn' : undefined },
  ]);
  root.append(kpis);

  root.append(
    panel(
      'Waiting on a person',
      lede(
        'Everything here is something the system would not decide on its own. It is waiting for a '
          + 'person, and none of it moves money while it waits. An item is either an ',
        concept('escalation', 'escalation'),
        ' or an unconfirmed payment awaiting reconciliation.',
      ),
      h(
        'p',
        {},
        data.items.length === 0
          ? badge('Queue is clear · No pending actions', 'good')
          : h(
              'span',
              {},
              `${data.critical} critical · ${data.warning} warning`,
            ),
      ),
      h(
        'dl',
        { class: 'facts' },
        h('dt', {}, concept('treasury', 'Treasury')),
        h('dd', {}, money(data.treasury_usdc)),
        h('dt', {}, concept('audit_chain', 'Audit entries')),
        h('dd', {}, String(data.audit_entries)),
      ),
      h(
        'p',
        { class: 'muted' },
        'Nothing on this page resolves anything. Acting on an item goes through the same approval or reconciliation path as doing it by hand.',
      ),
    ),
  );

  if (data.items.length === 0) {
    root.append(panel('Issues', h('p', { class: 'muted' }, 'No escalations, no unconfirmed settlements, no unrecorded payments, and the audit chain verifies.')));
  }
  for (const item of data.items) {
    const detail = detailTable(item);
    const classes = `card finding ${item.severity === 'critical' ? 'critical' : item.severity === 'warning' ? 'warning' : ''}`;
    const head = h(
      'div',
      { class: 'finding-head' },
      h('span', { class: 'finding-code' }, humanizeCode(item.code)),
      badge(item.severity, tone(item.severity)),
    );
    const destination = item.code === 'reserve_breached' || item.code.includes('screen') ? 'treasury'
      : item.code.includes('worker') ? 'worker' : item.code === 'audit_chain_broken' ? 'audit' : 'setup';
    const actions = detail ? null : h('a', { class: 'btn', href: `#/${destination}` }, `Open ${destination === 'treasury' ? 'treasury & risk' : destination}`);
    root.append(
      h(
        'section',
        { class: classes },
        head,
        h('p', {}, item.summary),
        nextStep('attention', item.code),
        detail,
        actions,
      ),
    );
  }

  const alertRows = (data.alerts || []).map((item) =>
    h(
      'tr',
      {},
      h('td', {}, badge(humanizeCode(item.code), tone(item.severity))),
      h('td', {}, item.severity),
      h('td', {}, item.summary),
    ),
  );
  root.append(
    panel(
      'Alerts from the last pass',
      data.alerts && data.alerts.length
        ? table(['Alert', 'Severity', 'Summary'], alertRows)
        : h('p', { class: 'muted' }, 'The last pass raised no alerts.'),
    ),
  );
}

registerView('attention', renderAttention);
