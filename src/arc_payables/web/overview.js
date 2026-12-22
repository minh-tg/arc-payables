// Business questions first; operational detail remains available without dominating the landing page.
import { api, apiPage, badge, concept, h, lede, logPanel, panel, registerView, sectionHeading, statGrid, table, workerHealth, formatAmount, formatDate, money } from './app.js';
import { demoJourney } from './journey.js';

const optional = (path) => api(path).catch(() => null);

// Overview only: the header label covers every other page. Shown only when the deployment says it
// is the hosted demo, because the text makes a claim about how the process was started.
export function hostedBanner(deployment) {
  if (!deployment?.hosted) return null;
  return h('section', { class: 'card finding warning', 'aria-labelledby': 'hosted-demo-title' },
    h('h2', { id: 'hosted-demo-title' }, 'Hosted demo with simulated payments'),
    h('p', {}, 'Payments and ledger entries here are simulated and no funds move. This deployment refuses to start with live provider settings or secrets.'),
    h('p', { class: 'muted' }, 'The data is disposable and may reset when the host restarts. ', h('a', { href: '#/setup' }, 'See the provider settings')),
  );
}

function activityLines(status) {
  if (!status) return [{ level: 'warn', message: 'Worker status could not be read. Open Worker to retry.' }];
  if (!status.last) return [{ level: 'warn', message: 'No background pass recorded. Manual review still works.' }];
  const last = status.last;
  return [
    { level: 'info', message: `Last recorded pass: ${last.started_at}. Tasks run on a periodic schedule.` },
    ...(last.detail?.steps || []).map((step) => ({
      level: step.failed || step.error ? 'error' : 'info',
      message: `${step.name}: ${step.acted}/${step.examined} acted, ${step.skipped || 0} skipped, ${step.failed || 0} failed${step.error ? ` · ${step.error}` : ''}`,
    })),
    { level: last.outcome === 'ok' ? 'info' : 'error', message: `Pass finished: ${last.outcome}.` },
  ];
}

async function renderOverview(root) {
  const [forecast, attention, worker, setup, plan] = await Promise.all([
    api('/forecast?days=30'), api('/attention'), optional('/worker/status'), optional('/setup'), optional('/plan'),
  ]);
  // The guided demo needs only its two invoices, so the overview reads those, and only in the demo,
  // rather than the whole invoice list.
  const demo = Boolean(setup?.deployment?.demo_available);
  const [demoRows, firstPage] = demo
    ? await Promise.all([
      Promise.all(['demo-invoice-legitimate', 'demo-invoice-suspicious'].map((id) => optional(`/invoices/${id}`))),
      apiPage('/invoices?limit=1').catch(() => null),
    ])
    : [[], null];
  const invoices = demoRows.filter(Boolean);
  // The demo can only load into an empty store, so the guide needs to know whether any invoice
  // exists at all, not only whether the two demo invoices do.
  const invoiceCount = firstPage?.total ?? invoices.length;
  // Count what the list below shows, so the card and the list never disagree. The tone stays calm
  // when nothing listed is a warning or worse.
  const listed = (attention.items || []).length;
  const waiting = (attention.critical || 0) + (attention.warning || 0);
  const notes = listed - waiting;
  const banner = hostedBanner(setup?.deployment);
  if (banner) root.append(banner);
  root.append(sectionHeading({ title: 'Payables at a glance', trailing: h('a', { class: 'btn btn-primary', href: '#/queue' }, 'Open payment queue') }));
  root.append(lede('Verified supplier invoices, bounded payments, and a ', concept('ledger', 'ledger'), ' that stays in sync. The policy decides what is safe; you decide how to resolve exceptions.'));
  root.append(statGrid([
    { label: 'Planned payment value', value: String(plan?.planned_spend_usdc ?? '—'), unit: 'USDC', note: 'Current read-only plan, not payment authorization', icon: 'check' },
    { label: 'Due in 30 days', value: String(forecast.due_within_horizon_usdc ?? '—'), unit: 'USDC', note: 'Includes obligations the agent cannot yet pay', icon: 'fileText' },
    { label: 'Available after reserve', value: String(plan?.spendable_usdc ?? '—'), unit: 'USDC', note: `Reserve floor: ${money(forecast.reserve_floor_usdc)}`, concept: 'reserve_floor', icon: 'wallet' },
    { label: 'Needs your attention', value: String(listed), tone: waiting ? 'warn' : 'good', note: `${attention.critical || 0} critical · ${attention.warning || 0} warning · ${notes} ${notes === 1 ? 'note' : 'notes'}`, icon: 'alert' },
  ]));
  if (!setup) root.append(h('p', { class: 'warn-text', role: 'status' }, 'Environment details unavailable. Payment mode must be confirmed again before submitting.'));
  const journey = demoJourney(invoices, setup?.deployment, invoiceCount);
  if (journey) root.append(h('details', { class: 'demo-guide', open: !(invoices || []).some((row) => row.invoice.id === 'demo-invoice-legitimate' && row.state === 'ERP_RECORDED') }, h('summary', {}, 'Guided demo · no on-chain funds move'), journey));
  else root.append(panel('Ready for your first payment?',
    h('p', { class: 'muted' }, 'Check the ledger connection, verify supplier destinations, and preview policy decisions before enabling unattended payments.'),
    h('a', { class: 'btn', href: '#/setup' }, 'Review setup checklist'),
  ));

  const items = (attention.items || []).slice(0, 5);
  const rows = items.map((item) => {
    const invoice = item.detail?.invoices?.[0] || item.detail?.payments?.[0];
    const href = invoice ? `#/invoice/${encodeURIComponent(invoice.invoice_id)}` : '#/attention';
    return h('tr', {},
      h('td', {}, badge(item.severity, item.severity === 'critical' ? 'bad' : item.severity === 'warning' ? 'warn' : 'neutral')),
      h('td', {}, item.summary),
      h('td', { style: 'white-space: nowrap;' }, invoice?.invoice_number || 'Deployment'),
      h('td', {}, h('a', { class: 'btn', href }, invoice ? 'Review invoice' : 'Resolve issue')),
    );
  });
  const exceptions = h('section', { class: 'card' },
    sectionHeading({ title: 'Needs your attention', count: listed, trailing: h('a', { class: 'btn', href: '#/attention' }, 'View all') }),
    rows.length ? table(['Priority', 'What needs attention', 'Invoice', 'Action'], rows) : h('p', { class: 'muted' }, 'No issues waiting on you. Open the queue to review upcoming payments.'),
  );
  const health = workerHealth(worker);
  const coverage = panel('Treasury coverage',
    h('p', {}, forecast.shortfall ? badge('Shortfall forecast', 'warn') : badge('Covered within horizon', 'good')),
    forecast.shortfall
      ? h('p', { class: 'guide-note' }, `From ${formatDate(forecast.shortfall_date)}, invoices worth ${money(forecast.shortfall_usdc)} cannot be paid without going below the reserve. Review inflows and payment timing.`)
      : h('p', { class: 'muted' }, 'Due obligations are covered while preserving the configured reserve.'),
    h('a', { class: 'btn', href: '#/treasury' }, 'Review cash coverage'),
    h('div', { class: 'health-summary' }, badge(health.label, health.tone === 'ok' ? 'good' : health.tone), h('a', { href: '#/worker' }, 'Worker history')),
  );
  root.append(h('div', { class: 'split' }, exceptions, coverage));

  const caps = forecast.guard_caps_usdc;
  root.append(h('details', { class: 'card' },
    h('summary', {}, 'Payment safeguards & recorded activity'),
    h('p', { class: 'muted' }, caps
      ? `${money(caps.per_payment)} per payment · ${formatAmount(caps.epoch)} per epoch · ${formatAmount(caps.recipient_epoch)} per recipient. Fixed at deployment; refunds do not restore spent allowance.`
      : 'No on-chain guard budgets were published by this provider. Demo values are not deployed contract limits.'),
    caps?.paused ? badge('Guard paused', 'bad') : null,
    h('p', { class: 'guide-note' }, 'An agent can advise, but it cannot approve an exception or choose a different recipient.'),
    logPanel(activityLines(worker)),
    setup ? h('a', { href: '#/setup' }, 'Configuration & decision layer') : null,
  ));
}

registerView('overview', renderOverview);
