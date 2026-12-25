// What this deployment still needs, and what breaks without it. Read-only: the console never writes
// a setting, because credentials belong in the environment and secret files rather than in a page
// reachable with one shared API key.

import { actionButton, api, badge, can, collapsible, concept, formatTimestamp, h, lede, nextStep, panel, refresh, registerView, sectionHeading, table, usesOIDC } from './app.js';

function stateBadge(state) {
  if (state === 'set') return badge('Set', 'good');
  if (state === 'demo_default') return badge('Example value', 'warn');
  if (state === 'not_needed') return badge('Not needed', '');
  if (state === 'off') return badge('Off', 'warn');
  return badge('missing', 'bad');
}

export async function renderSetup(root) {
  const data = await api('/setup');
  root.append(sectionHeading({ title: 'Setup' }));

  const stages = [
    ['Connect ERPNext', 'Check that invoices, supplier wallets and accounts arrive correctly.'],
    ['Verify the supplier wallets', 'Ask each supplier for their wallet, then tick it as verified in ERPNext.'],
    ['Check the limits', 'Look at the reserve and the payment limits. Then run the live checks below.'],
    ['Pay one small invoice', 'Run its checks, pay it, and look for the booking in ERPNext.'],
  ];
  root.append(panel('Before your first payment',
    h('p', { class: 'muted' }, 'Do these in order.'),
    h('ol', { class: 'setup-stages' }, stages.map(([title, description], index) => h('li', {}, h('span', { class: 'step-number' }, index + 1), h('div', {}, h('h3', {}, title), h('p', {}, description))))),
    h('a', { class: 'btn', href: '#/queue' }, 'Open invoices'),
  ));

  root.append(
    panel(
      'Configuration',
      lede(
        'Open a section below to see what each setting is for.',
      ),
      h(
        'p',
        {},
        data.ready
          ? badge('Nothing is missing', 'good')
          : badge(`${data.missing.length} ${data.missing.length === 1 ? 'setting' : 'settings'} missing`, 'bad'),
      ),
      h(
        'dl',
        { class: 'facts' },
        data.missing.length ? [h('dt', {}, 'Missing'), h('dd', {}, data.missing.join(', '))] : null,
        data.demo_defaults.length ? [h('dt', {}, 'Still an example value'), h('dd', {}, data.demo_defaults.join(', '))] : null,
      ),
      h(
        'p',
        { class: 'muted' },
        'Passwords and keys are never shown here.',
      ),
    ),
  );

  for (const group of data.groups) {
    const rows = group.requirements.map((item) =>
      h(
        'tr',
        {},
        h('td', { class: 'mono' }, item.env),
        h('td', {}, stateBadge(item.state), ['demo_default', 'off'].includes(item.state) ? nextStep('setup', item.state) : null),
        h('td', {}, item.value === null || item.value === undefined ? '—' : String(item.value)),
        h('td', { class: 'muted' }, item.breaks),
      ),
    );
    // A group with nothing missing and no example value left starts closed, so the screen opens on what
    // still needs doing. Outside the demo, a group still on a stand-in provider (fixture screening, a
    // mock connector) stays open even though its setting is present. The demo pays nothing, so there an
    // example value or an unused setting is no reason to keep a group open.
    const live = data.deployment?.mode !== 'demo';
    const standIn = group.requirements.some((item) => ['fixture', 'mock', 'unavailable'].includes(String(item.value)));
    const unfinished = group.requirements.some((item) => ['demo_default', 'off'].includes(item.state));
    const settled = group.complete && !(live && (unfinished || standIn));
    root.append(
      (settled ? collapsible : panel)(
        // Only a group that needs something gets a badge.
        group.complete ? group.name : h('span', {}, `${group.name} `, badge('incomplete', 'warn')),
        h('p', { class: 'muted' }, group.summary),
        table(['Setting', 'State', 'Value', 'Without it'], rows),
      ),
    );
  }

  const results = h('div', {});
  const run = h(
    'button',
    {
      onclick: async (event) => {
        event.target.disabled = true;
        event.target.textContent = 'Checking…';
        try {
          const outcome = await api('/setup/checks', { method: 'POST' });
          const rows = outcome.checks.map((check) =>
            h(
              'tr',
              {},
              h('td', {}, check.name),
              h('td', {}, check.ok ? badge('ok', 'good') : badge('failed', 'bad')),
              h('td', {}, check.detail),
            ),
          );
          results.replaceChildren(table(['Check', 'Result', 'Detail'], rows));
          for (const check of outcome.checks) {
            if (check.name === 'arc testnet and guard' && check.findings) {
              results.append(
                h(
                  'details',
                  {},
                  h('summary', {}, `All results (${check.findings.length})`),
                  h('ul', { class: 'tight' }, check.findings.map((line) => h('li', {}, line))),
                ),
              );
            }
          }
        } catch (error) {
          results.replaceChildren(h('p', { class: 'error' }, String(error.message)));
        } finally {
          event.target.disabled = false;
          event.target.textContent = 'Run live checks';
        }
      },
    },
    'Run live checks',
  );

  root.append(
    panel(
      'Live checks',
      lede(
        'Connects to ERPNext and the ', concept('guard', 'payment contract'), ' and compares them with your settings.',
      ),
      h(
        'p',
        { class: 'muted' },
        'Nothing is changed or paid.',
      ),
      can('operate')
        ? h('div', { class: 'credentials' }, run)
        : h('p', { class: 'muted' }, 'Only operators can run them.'),
      results,
    ),
  );

  root.append(emergencyControlsPanel(data));
  root.append(provisioningPanel());
}

function emergencyControlsPanel(data) {
  const guard = data?.guard || {};
  const agreed = guard.start_agreed_by || [];
  const feedback = h('div', { role: 'status', 'aria-live': 'polite' });
  const approval = data?.deployment?.approval;
  // With shared keys nobody is signed in, so the person who agrees types a name.
  const name = guard.paused && !usesOIDC() && (approval === 'token' || guard.approvals_needed > 1)
    ? h('input', { id: 'allow-reviewer', placeholder: 'Your name', required: true, maxlength: 120 }) : null;

  const stop = (label) => actionButton(label, async () => {
    if (!confirm('Stop all payments now?')) return;
    const result = await api('/guard/pause', { method: 'POST' });
    const lines = ['All payments are stopped.'];
    if (result.already_started) lines.push(`${result.already_started === 1 ? 'One payment had' : `${result.already_started} payments had`} already started and can still go through.`);
    feedback.replaceChildren(h('p', { class: 'good' }, lines.join(' ')));
    setTimeout(() => refresh(), result.already_started ? 6000 : 1000);
  }, feedback, { class: 'btn danger', 'data-action': 'stop-payments' });
  const allow = actionButton('Allow payments again', async () => {
    if (name && !name.reportValidity()) return;
    if (!confirm('Allow payments again?')) return;
    const result = await api('/guard/unpause', { method: 'POST', approval: approval === 'token', body: name ? { reviewer: name.value.trim() } : {} });
    feedback.replaceChildren(h('p', { class: 'good' }, result.waiting_for_second_person ? 'Saved. A second person has to agree too.' : 'Payments are allowed again.'));
    setTimeout(() => refresh(), 1000);
  }, feedback, { class: 'btn', 'data-action': 'allow-payments' });

  const controls = [];
  if (!guard.paused && can('stop')) controls.push(stop('Stop all payments'));
  if (guard.paused && can('approve')) controls.push(allow);
  if (guard.paused && agreed.length && can('stop')) controls.push(stop('Keep them stopped'));
  return panel(
    'Emergency stop',
    lede('Stops all manual and automatic payments until they are allowed again.'),
    h('p', {}, guard.paused ? badge('Payments are stopped', 'bad') : badge('Payments are allowed', 'good')),
    guard.paused ? h('p', {}, `Stopped ${usesOIDC() ? `by ${guard.stopped_by}, ` : ''}${formatTimestamp(guard.stopped_at)}.`) : null,
    agreed.length ? h('p', {}, `${agreed.join(', ')} agreed to allow them again. A second person has to agree too.`)
      : guard.paused && guard.approvals_needed > 1 ? h('p', {}, 'Two people have to agree before payments are allowed again.') : null,
    guard.contract_paused ? h('p', { class: 'warn-text' }, 'The payment contract itself is paused too. Whoever holds the contract\'s treasurer key has to end that.') : null,
    name && can('approve') ? h('label', { class: 'field', for: 'allow-reviewer' }, h('span', {}, 'Name'), name) : null,
    controls.length ? h('div', { class: 'credentials' }, controls)
      : h('p', { class: 'muted' }, guard.paused ? 'Only an approver can allow payments again.' : 'Only operators, approvers and admins can do this.'),
    feedback,
  );
}

// Provisioning creates accounts, roles and sandbox documents in ERPNext. The console does not apply it:
// the preview is read-only, and applying is a deliberate command-line step on a disposable sandbox.
function provisioningPanel() {
  return panel(
    'Set up an ERPNext test company',
    lede(
      'This command adds example documents to an ERPNext test company. Do not run it on your real books.',
    ),
    h('p', { class: 'muted' }, 'Without --apply it only prints what it would create:'),
    h('pre', {}, "uv run arc-payables-erpnext-bootstrap --company 'Arc Demo Inc' --wallet <supplier wallet> --quantity 1 --rate 0.01 --invoice-reference <reference>"),
    h('p', { class: 'muted' }, 'Add --apply once the list looks right.'),
  );
}

registerView('setup', renderSetup);
