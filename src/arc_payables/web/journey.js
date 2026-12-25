// The guided demo uses real workflow records. Merely opening this view never changes them.
import { actionButton, api, badge, can, explain, h, humanizeCode, refresh } from './app.js';

export function journeyProgress(invoices) {
  const eligible = invoices.find((row) => row.invoice.id === 'demo-invoice-legitimate');
  const blocked = invoices.find((row) => row.invoice.id === 'demo-invoice-suspicious');
  return {
    eligible, blocked,
    captured: Boolean(eligible && blocked),
    evaluated: Boolean(eligible?.decision && blocked?.decision && blocked.decision.policy_checks.some((check) => !check.passed && !check.overridable)),
    recorded: eligible?.state === 'ERP_RECORDED',
  };
}

export function demoJourney(invoices, deployment, invoiceCount = invoices.length) {
  if (!deployment?.demo_available || !can('operate')) return null;
  const progress = journeyProgress(invoices);
  const feedback = h('div', { role: 'status', 'aria-live': 'polite' });
  const invoiceLink = (row, text) => row ? h('a', { class: 'btn', href: `#/invoice/${encodeURIComponent(row.invoice.id)}` }, text) : null;
  const initialize = actionButton('Load example invoices', async () => {
    await api('/demo/start', { method: 'POST' });
    await refresh();
  }, feedback, { class: 'btn-primary', 'data-action': 'start-demo' });
  // No reset control: existing evidence, payments and fixtures are never overwritten by onboarding.
  const start = progress.captured
    ? badge('Loaded', 'good')
    : invoiceCount
      ? h('a', { class: 'btn', href: '#/queue' }, 'Open invoices')
      : initialize;
  const isHistoryVerified = sessionStorage.getItem('demo_audit_verified') === 'true';
  const steps = [
    ['Load two invoices', progress.captured, 'One is fine. The other has a wrong amount and a different wallet address.', start],
    ['Run the checks', progress.evaluated, 'Open each invoice and run its checks. The first passes. The second is put on hold.', h('div', { class: 'action-row' }, invoiceLink(progress.eligible, 'Open the good invoice'), invoiceLink(progress.blocked, 'Open the bad invoice'))],
    ['Pay the good one', progress.recorded, 'Check the amount and the supplier, then pay. The payment is simulated.', invoiceLink(progress.eligible, progress.recorded ? 'See the payment' : 'Go to payment')],
    ['Check the history', isHistoryVerified, 'Every step is logged and signed. This checks that no entry was edited.', isHistoryVerified
      ? badge('No changes found', 'good')
      : actionButton('Check history', async () => {
          const result = await api('/audit/verify');
          if (result.ok) {
            sessionStorage.setItem('demo_audit_verified', 'true');
            await refresh();
          } else {
            feedback.replaceChildren(badge(`Problem with entry #${result.first_broken_id}: ${explain('audit', result.reason) || humanizeCode(result.reason)}`, 'bad'));
          }
        }, feedback)],
  ];
  // Open until every step is done, so paying the good invoice does not hide the bad one.
  const finished = steps.every(([, done]) => done);
  return h('details', { class: 'demo-guide', open: !finished },
    h('summary', {}, finished ? 'All four steps are done. Show them again' : 'Try it with two example invoices'),
    h('div', { class: 'card' }, h('ol', { class: 'journey' }, steps.map(([title, done, description, action], index) =>
      h('li', { class: done ? 'journey-step done' : 'journey-step' },
        h('span', { class: 'step-number', 'aria-label': done ? `Step ${index + 1} complete` : `Step ${index + 1}` }, done ? '✓' : index + 1),
        h('div', {}, h('h3', {}, title), h('p', { class: 'muted' }, description), action),
      ),
    )), feedback),
  );
}
