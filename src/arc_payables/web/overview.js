// Business questions first; operational detail remains available without dominating the landing page.
import { api, apiPage, badge, concept, h, lede, logPanel, panel, registerView, sectionHeading, statGrid, table, workerHealth, formatDate, money } from './app.js';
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

// The limits themselves, on the first screen. A cap of 0 is switched off in the contract, so it is not listed.
function contractLimits(caps, deployment) {
  let text;
  if (caps) {
    const period = `${caps.epoch_days} ${caps.epoch_days === 1 ? 'day' : 'days'}`;
    text = [
      caps.per_payment ? `${money(caps.per_payment)} per payment` : null,
      caps.epoch ? `${money(caps.epoch)} every ${period}` : null,
      caps.recipient_epoch ? `${money(caps.recipient_epoch)} per recipient every ${period}` : null,
    ].filter(Boolean).join(' · ') || 'None are switched on, so the contract does not limit what is paid.';
  } else if (deployment?.payment_provider === 'mock') {
    text = 'This demo has no contract. A live deployment shows its limits per payment, per period and per recipient here.';
  } else if (deployment?.payment_provider === 'circle') {
    text = ['Not shown here for Circle yet. The live checks in ', h('a', { href: '#/setup' }, 'Setup'), ' read them from the contract.'];
  } else {
    text = 'They could not be read. Refresh to try again.';
  }
  return h('p', { class: 'contract-limits' },
    h('strong', {}, 'Contract limits '),
    text,
    caps?.paused ? badge('Payments paused', 'bad') : null,
  );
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
  root.append(lede('The agent proposes payments. It can\'t choose who gets paid, because the payee comes from the supplier record, and it can\'t pay more than the ', concept('guard', 'payment contract'), ' allows.'));
  root.append(statGrid([
    { label: 'Planned payment value', value: String(plan?.planned_spend_usdc ?? '—'), unit: 'USDC', note: 'Proposed, not authorized yet', icon: 'check' },
    { label: 'Due in 30 days', value: String(forecast.due_within_horizon_usdc ?? '—'), unit: 'USDC', note: 'Includes invoices on hold', icon: 'fileText' },
    { label: 'Available after reserve', value: String(plan?.spendable_usdc ?? '—'), unit: 'USDC', note: `Reserve floor: ${money(forecast.reserve_floor_usdc)}`, concept: 'reserve_floor', icon: 'wallet' },
    { label: 'Needs your attention', value: String(listed), tone: waiting ? 'warn' : listed ? undefined : 'good', note: `${attention.critical || 0} critical · ${attention.warning || 0} ${attention.warning === 1 ? 'warning' : 'warnings'} · ${notes} ${notes === 1 ? 'note' : 'notes'}`, icon: 'alert' },
  ]));
  root.append(contractLimits(forecast.guard_caps_usdc, setup?.deployment));
  if (!setup) root.append(h('p', { class: 'warn-text', role: 'status' }, 'Environment details unavailable. Payment mode must be confirmed again before submitting.'));
  const journey = demoJourney(invoices, setup?.deployment, invoiceCount);
  if (journey) root.append(h('details', { class: 'demo-guide', open: !(invoices || []).some((row) => row.invoice.id === 'demo-invoice-legitimate' && row.state === 'ERP_RECORDED') }, h('summary', {}, 'Guided demo · no on-chain funds move'), journey));
  else root.append(panel('Ready for your first payment?',
    h('p', { class: 'muted' }, 'Check the connection to your accounting system and the supplier wallets before you turn on automatic payments.'),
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
    sectionHeading({ title: 'Needs your attention', trailing: h('a', { class: 'btn', href: '#/attention' }, 'View all') }),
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

  root.append(h('details', { class: 'card' },
    h('summary', {}, 'Recorded worker activity'),
    logPanel(activityLines(worker)),
    setup ? h('a', { href: '#/setup' }, 'Configuration & decision layer') : null,
  ));
}

registerView('overview', renderOverview);
