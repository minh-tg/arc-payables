// The worker's face: recent passes, whether they finished cleanly, and what they asked
// a human to look at. Read-only. Alerts are recorded on the pass, not recomputed here.

import { actionButton, api, badge, can, formatTimestamp, h, humanizeCode, lede, nextStep, panel, plainWords, planResult, refresh, registerView, sectionHeading, table } from './app.js';

// Backups are local copies of the live database, verified before they are published. A restore drill
// proves a copy is usable by restoring it into a scratch file. Nothing here ships data off the host.
// Taking a backup re-renders the view, which would erase its own confirmation, so the message is carried
// across the re-render once and shown by the panel that draws next.
let backupFlash = null;

export function backupNote(status) {
  if (!status?.overdue) return null;
  return h('p', { class: 'error', role: 'alert' }, status.newest_at
    ? `The last good backup is from ${formatTimestamp(status.newest_at)}. Check whether the backup job is running.`
    : 'There is no backup yet. Check whether the backup job is running.');
}

async function backupsPanel() {
  const listing = await api('/backups');
  const feedback = h('div', { role: 'status', 'aria-live': 'polite' });
  if (backupFlash) {
    feedback.append(h('p', { role: 'status' }, backupFlash));
    backupFlash = null;
  }
  const rows = listing.backups.map((item) =>
    h(
      'tr',
      {},
      h('td', { class: 'mono' }, item.name),
      h('td', {}, item.complete ? badge('complete', 'good') : badge('incomplete', 'bad')),
      h('td', {}, item.created_at || '—'),
      h('td', {}, item.data_reaches || '—'),
      h('td', { class: 'num' }, item.size_bytes != null ? `${item.size_bytes} bytes` : '—'),
      h(
        'td',
        {},
        !item.complete
          ? h('span', { class: 'muted' }, 'Cannot be restored')
          : can('operate')
            ? actionButton('Test restore', async () => {
                const drill = await api('/backups/restore-drill', { method: 'POST', body: { backup: item.name } });
                feedback.replaceChildren(h(
                  'p',
                  { role: 'status' },
                  `${item.name} can be restored. The test took ${drill.restore_seconds} s.`,
                ));
              }, feedback)
            : h('span', { class: 'muted' }, 'Operators only'),
      ),
    ),
  );
  const backUp = can('operate')
    ? actionButton('Back up now', async () => {
        const made = await api('/backups', { method: 'POST' });
        backupFlash = `Backup ${made.name} saved and checked.`;
        await refresh();
      }, feedback, { class: 'btn-primary' })
    : h('p', { class: 'muted' }, 'Only operators can make backups.');
  return panel(
    'Backups',
    lede(
      'Backups are stored on this server only. Copy them somewhere else as well.',
    ),
    backupNote(listing.status),
    h('div', { class: 'credentials' }, backUp),
    feedback,
    table(['File', 'State', 'Made at', 'Data up to', 'Size', ''], rows),
  );
}

// One test alert through the same sink the worker uses, so delivery is shown rather than assumed.
function alertTestPanel() {
  const feedback = h('div', { role: 'status', 'aria-live': 'polite' });
  const send = can('operate')
    ? actionButton('Send test alert', async () => {
        const outcome = await api('/alerts/test', { method: 'POST' });
        feedback.replaceChildren(outcome.delivered
          ? h('p', { role: 'status' }, `Sent to ${outcome.destination}.`)
          : h('p', { class: 'error', role: 'alert' }, `Could not send to ${outcome.destination}: ${outcome.error}`));
      }, feedback, { class: 'btn-primary' })
    : h('p', { class: 'muted' }, 'Only operators can send a test alert.');
  return panel(
    'Test the alerts',
    lede(
      'Sends a test message to the address where alerts go.',
    ),
    h('div', { class: 'credentials' }, send),
    feedback,
  );
}


function levelTone(level) {
  if (level === 'critical') return 'bad';
  if (level === 'warning') return 'warn';
  return '';
}

function outcomeTone(outcome) {
  if (outcome === 'ok') return 'good';
  if (outcome === 'failed' || outcome === 'degraded') return 'bad';
  return 'warn';
}

function stepSummary(step) {
  const acted = `${step.acted}/${step.examined}`;
  if (step.failed) return `${acted} (${step.failed} failed)`;
  if (step.error) return `${acted} (error)`;
  return acted;
}

// A run's own result. "Failed" here is the run, not a payment.
const passWord = (outcome) => ({ ok: 'Finished', degraded: 'Finished with problems', failed: 'Stopped early' })[outcome] || humanizeCode(outcome);

// Why a step did not act on something. A pass that declines a payable has to say why, or the
// operator cannot tell a missing FX rate from an outage.
const MAX_NOTES = 3;

export function stepNotes(step) {
  const detail = step.detail || {};
  const notes = [];
  if (step.error) notes.push(step.error);

  const declined = detail.declined || [];
  for (const item of declined.slice(0, MAX_NOTES)) {
    notes.push(`${item.external_id}: ${item.reason || item.code}`);
  }
  const declinedTotal = Object.values(detail.declined_codes || {}).reduce((sum, n) => sum + n, 0);
  if (declinedTotal > declined.length) {
    notes.push(`and ${declinedTotal - declined.length} more not imported`);
  }

  for (const [code, count] of Object.entries(detail.refusals || {})) {
    notes.push(`${count} not paid: ${humanizeCode(code)}`);
  }
  for (const item of (detail.errors || []).slice(0, MAX_NOTES)) {
    notes.push(`${item.invoice_id || item.external_id}: ${item.error}`);
  }
  if (detail.deferred) notes.push(`${detail.deferred} left for the next run`);
  if (detail.waiting) notes.push(`${detail.waiting} waiting to be booked again`);
  if (detail.stopped_reason) notes.push(`Stopped: ${humanizeCode(detail.stopped_reason)}`);
  if (detail.reevaluated?.length) notes.push(`${detail.reevaluated.length} checked again`);
  // A payment or an empty plan already shows in the counts, so only the plans with a reason are named.
  const explained = (detail.plans || []).map((item) => planResult(item.status, item.reason)).filter(({ why }) => why);
  for (const { label, why } of explained.slice(0, MAX_NOTES)) notes.push(`${label}: ${why}`);
  if (explained.length > MAX_NOTES) notes.push('See Invoices for more.');
  return notes;
}

async function renderWorker(root) {
  const status = await api('/worker/status');
  root.append(
    sectionHeading({
      title: 'Automation',
    }),
  );

  const last = status.last;
  const facts = h(
    'dl',
    { class: 'facts' },
    h('dt', {}, 'Last run'),
    h('dd', {}, last ? `${formatTimestamp(last.finished_at)} · ${passWord(last.outcome)}` : '—'),
    h('dt', {}, 'Failed runs in a row'),
    h('dd', {}, String(status.consecutive_failures)),
    h('dt', {}, 'Runs in total'),
    h('dd', {}, String(status.observed)),
  );

  root.append(
    panel(
      'Automatic runs',
      lede(
        'Each run imports open bills, checks them, pays what passed if automatic payments are on, and books the payments.',
      ),
      status.last ? facts : h('p', { class: 'muted' }, 'It has not run yet.'),
      h('a', { href: '#/queue' }, 'See past pay plans'),
      last && last.detail && last.detail.stopped_reason
        ? h('p', { class: 'error' }, `Stopped: ${last.detail.stopped_reason}`)
        : null,
    ),
  );

  const alerts = status.alerts || [];
  const alertRows = alerts.map((item) =>
    h(
      'tr',
      {},
      h('td', {}, badge(humanizeCode(item.code), levelTone(item.severity)), plainWords('alerts', item.code)),
      h('td', {}, item.severity),
      h('td', {}, item.summary, nextStep('alerts', item.code)),
    ),
  );
  const delivery = status.alert_delivery || [];
  root.append(
    panel(
      'Alerts from the last run',
      alerts.length
        ? table(['Alert', 'Severity', 'Details'], alertRows)
        : h('p', { class: 'muted' }, 'None.'),
      delivery.length
        ? h('p', { class: 'muted' }, `Could not send: ${delivery.map((item) => `${humanizeCode(item.code)}: ${item.error}`).join('; ')}`)
        : null,
    ),
  );

  const steps = (last && last.detail && last.detail.steps) || [];
  const stepRows = steps.map((step) => {
    const notes = stepNotes(step);
    return h(
      'tr',
      {},
      h('td', {}, humanizeCode(step.name), plainWords('steps', step.name)),
      h('td', {}, stepSummary(step)),
      h('td', { class: 'num' }, String(step.skipped)),
      h('td', {}, step.failed || step.error ? badge('Problem', 'bad') : badge('OK', 'good')),
      h(
        'td',
        { class: 'muted' },
        notes.length
          ? h('ul', { class: 'tight' }, notes.map((note) => h('li', {}, note)))
          : '',
      ),
    );
  });
  if (last) {
    root.append(
      panel(
        `Last run · ${formatTimestamp(last.started_at)}`,
        h('p', { class: 'muted' }, `Result: ${passWord(last.outcome)}`),
        plainWords('passes', last.outcome),
        table(['Step', 'Done / looked at', 'Skipped', 'Status', 'Notes'], stepRows),
      ),
    );
  }

  const outcomes = status.outcomes || {};
  const entries = Object.entries(outcomes);
  const nextSteps = entries.map(([outcome]) => nextStep('passes', outcome));
  // A column that is always empty reads as unfinished work, so it only appears when a pass in the
  // list actually asks something of a person.
  const withNext = nextSteps.some(Boolean);
  const outcomeRows = entries.map(([outcome, count], index) =>
    h(
      'tr',
      {},
      h('td', {}, badge(passWord(outcome), outcomeTone(outcome))),
      h('td', { class: 'num' }, String(count)),
      withNext ? h('td', {}, nextSteps[index]) : null,
    ),
  );
  root.append(
    panel(
      'All runs',
      table(withNext ? ['Result', 'Runs', 'What to do'] : ['Result', 'Runs'], outcomeRows),
    ),
  );

  root.append(alertTestPanel());
  root.append(await backupsPanel());
}

registerView('worker', renderWorker);
