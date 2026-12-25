// Business questions first; operational detail remains available without dominating the landing page.
import { api, apiPage, badge, concept, h, logPanel, panel, registerView, sectionHeading, statGrid, table, workerHealth, formatDate, formatPeriod, formatTimestamp, humanizeCode, money } from './app.js';
import { demoJourney } from './journey.js';

const optional = (path) => api(path).catch(() => null);

// Overview only: the header label covers every other page. Shown only when the deployment says it
// is the hosted demo, because the text makes a claim about how the process was started.
export function hostedBanner(deployment) {
  if (!deployment?.hosted) return null;
  return h('section', { class: 'card finding warning', 'aria-labelledby': 'hosted-demo-title' },
    h('h2', { id: 'hosted-demo-title' }, 'This is a demo'),
    h('p', {}, 'Payments and bookings are simulated. No money moves.'),
    h('p', { class: 'muted' }, 'Everyone uses the same data, and it may reset at any time. ', h('a', { href: '#/setup' }, 'See the setup')),
  );
}

// What the amount means. It comes from a trial run of the checks, which does not look at a stop.
function payableNote(plan, attention) {
  if (!plan) return 'Could not be read';
  if ((attention.items || []).some((item) => ['payments_stopped', 'guard_paused'].includes(item.code))) return 'Payments are stopped';
  if (Number(plan.planned_spend_usdc)) return 'Would pass the checks';
  return plan.excluded?.length ? 'No open invoice can be paid yet' : 'No open invoices';
}

// Only what there is. A row of zeros says nothing.
function attentionNote(critical, warnings, notes) {
  return [
    critical ? `${critical} critical` : null,
    warnings ? `${warnings} ${warnings === 1 ? 'warning' : 'warnings'}` : null,
    notes ? `${notes} ${notes === 1 ? 'note' : 'notes'}` : null,
  ].filter(Boolean).join(' · ') || 'Nothing to do';
}

function activityLines(status) {
  if (!status) return [{ level: 'warn', message: 'The automation status could not be read. Refresh to try again.' }];
  if (!status.last) return [{ level: 'warn', message: 'The automation has not run yet. You can still pay invoices by hand.' }];
  const last = status.last;
  return [
    { level: 'info', message: `Last run started ${formatTimestamp(last.started_at)}.` },
    ...(last.detail?.steps || []).map((step) => ({
      level: step.failed || step.error ? 'error' : 'info',
      message: `${humanizeCode(step.name)}: ${step.acted} of ${step.examined} done, ${step.skipped || 0} skipped, ${step.failed || 0} failed${step.error ? ` · ${step.error}` : ''}`,
    })),
    { level: last.outcome === 'ok' ? 'info' : 'error', message: last.outcome === 'ok' ? 'Run finished.' : last.outcome === 'degraded' ? 'Run finished with problems.' : 'Run stopped early.' },
  ];
}

// The limits themselves, on the first screen. A cap of 0 is switched off in the contract, so it is not listed.
function contractLimits(caps, deployment) {
  let text;
  if (caps) {
    const period = formatPeriod(caps.epoch_seconds);
    text = [
      caps.per_payment ? `${money(caps.per_payment)} per payment` : null,
      caps.epoch ? `${money(caps.epoch)} every ${period}` : null,
      caps.recipient_epoch ? `${money(caps.recipient_epoch)} per supplier every ${period}` : null,
    ].filter(Boolean).join(' · ') || 'None set.';
  } else if (deployment?.payment_provider === 'mock') {
    text = 'None in the demo.';
  } else if (deployment?.payment_provider === 'circle') {
    text = ['Run the live checks in ', h('a', { href: '#/setup' }, 'Setup'), ' to see them.'];
  } else {
    text = 'Could not be read. Refresh to try again.';
  }
  return h('p', { class: 'contract-limits' },
    h('strong', {}, 'Payment limits '),
    text,
    caps?.paused ? badge('Payments paused', 'bad') : null,
  );
}

export async function renderOverview(root) {
  const [forecast, attention, worker, setup, plan] = await Promise.all([
    optional('/forecast?days=30'), api('/attention'), optional('/worker/status'), optional('/setup'), optional('/plan'),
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
  root.append(sectionHeading({ title: 'What you owe', trailing: h('a', { class: 'btn btn-primary', href: '#/queue' }, 'Open invoices') }));
  root.append(statGrid([
    { label: 'Can be paid', value: String(plan?.planned_spend_usdc ?? '—'), unit: 'USDC', note: payableNote(plan, attention), icon: 'check' },
    { label: 'Due in 30 days', value: String(forecast?.due_within_horizon_usdc ?? '—'), unit: 'USDC', note: 'Includes invoices on hold', icon: 'fileText' },
    { label: 'Available', value: String(plan?.spendable_usdc ?? '—'), unit: 'USDC', note: forecast ? `After keeping ${money(forecast.reserve_floor_usdc)} in reserve` : 'The balance could not be read', concept: 'reserve_floor', icon: 'wallet' },
    { label: 'Needs attention', value: String(listed), tone: waiting ? 'warn' : listed ? undefined : 'good', note: attentionNote(attention.critical || 0, attention.warning || 0, notes), icon: 'alert' },
  ]));
  root.append(contractLimits(forecast?.guard_caps_usdc, setup?.deployment));
  if (!setup) root.append(h('p', { class: 'warn-text', role: 'status' }, 'Could not tell whether payments are real or simulated. Refresh before you pay anything.'));
  const journey = demoJourney(invoices, setup?.deployment, invoiceCount);
  if (journey) root.append(journey);
  else root.append(panel('Before your first payment',
    h('p', { class: 'muted' }, 'Check that ERPNext is connected and the supplier wallets are verified.'),
    h('a', { class: 'btn', href: '#/setup' }, 'Open setup'),
  ));

  const items = (attention.items || []).slice(0, 5);
  const rows = items.map((item) => {
    const invoice = item.detail?.invoices?.[0] || item.detail?.payments?.[0];
    const href = invoice ? `#/invoice/${encodeURIComponent(invoice.invoice_id)}` : '#/attention';
    return h('tr', {},
      h('td', {}, badge(item.severity, item.severity === 'critical' ? 'bad' : item.severity === 'warning' ? 'warn' : 'neutral')),
      h('td', {}, item.summary),
      h('td', { style: 'white-space: nowrap;' }, invoice?.invoice_number || '—'),
      h('td', { style: 'white-space: nowrap;' }, h('a', { class: 'btn', href }, invoice ? 'Open invoice' : 'Details')),
    );
  });
  const exceptions = h('section', { class: 'card' },
    sectionHeading({ title: 'Needs attention', trailing: h('a', { class: 'btn', href: '#/attention' }, 'Show all') }),
    rows.length ? table(['Priority', 'Problem', 'Invoice', ''], rows) : h('p', { class: 'muted' }, 'Nothing right now.'),
  );
  const health = workerHealth(worker);
  const coverage = panel('Cash',
    h('p', {}, !forecast ? badge('Unknown', 'warn') : forecast.shortfall ? badge('Not enough for everything due', 'warn') : badge('Enough for everything due', 'good')),
    !forecast
      ? h('p', { class: 'muted' }, 'The balance could not be read, so there is no forecast.')
      : forecast.shortfall
      ? h('p', { class: 'guide-note' }, `From ${formatDate(forecast.shortfall_date)}, invoices worth ${money(forecast.shortfall_usdc)} cannot be paid without going below the reserve.`)
      : h('p', { class: 'muted' }, 'Everything due in the next 30 days can be paid, and the reserve stays intact.'),
    h('a', { class: 'btn', href: '#/treasury' }, 'Open cash forecast'),
    h('div', { class: 'health-summary' }, badge(health.label, health.tone === 'ok' ? 'good' : health.tone), h('a', { href: '#/worker' }, 'Automation')),
  );
  root.append(h('div', { class: 'split' }, exceptions, coverage));

  root.append(h('details', { class: 'card' },
    h('summary', {}, 'Last automatic run'),
    logPanel(activityLines(worker)),
  ));
}

registerView('overview', renderOverview);
