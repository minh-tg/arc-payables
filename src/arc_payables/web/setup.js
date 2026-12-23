// What this deployment still needs, and what breaks without it. Read-only: the console never writes
// a setting, because credentials belong in the environment and secret files rather than in a page
// reachable with one shared API key.

import { api, badge, can, collapsible, concept, errorPanel, h, lede, nextStep, panel, refresh, registerView, sectionHeading, table } from './app.js';

function stateBadge(state) {
  if (state === 'set') return badge('Set', 'good');
  if (state === 'demo_default') return badge('Example value', 'warn');
  if (state === 'not_needed') return badge('Not needed', '');
  if (state === 'off') return badge('Off', 'warn');
  return badge('missing', 'bad');
}

async function renderSetup(root) {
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
        'The tables below show what each setting is for.',
      ),
      h(
        'p',
        {},
        data.ready
          ? badge('Nothing is missing', 'good')
          : badge(`${data.missing.length} setting(s) missing`, 'bad'),
      ),
      h(
        'dl',
        { class: 'facts' },
        h('dt', {}, 'Missing'),
        h('dd', {}, data.missing.join(', ') || 'none'),
        h('dt', {}, 'Still an example value'),
        h('dd', {}, data.demo_defaults.join(', ') || 'none'),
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
    // A group with nothing missing and no demo value left starts closed, so the screen opens on what
    // still needs doing. Outside the demo, a group still on a stand-in provider (fixture screening, a
    // mock connector) stays open even though its setting is present.
    const live = data.deployment?.mode !== 'demo';
    const standIn = group.requirements.some((item) => ['fixture', 'mock', 'unavailable'].includes(String(item.value)));
    const settled = group.complete && !group.requirements.some((item) => ['demo_default', 'off'].includes(item.state)) && !(live && standIn);
    root.append(
      (settled ? collapsible : panel)(
        h('span', {}, `${group.name} `, group.complete ? badge('complete', 'good') : badge('incomplete', 'warn')),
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
  const isPaused = Boolean(data?.guard?.paused);
  const feedback = h('div');
  const actionBtn = h('button', {
    class: isPaused ? 'btn' : 'btn danger',
    type: 'button',
    onclick: async () => {
      feedback.replaceChildren();
      const endpoint = isPaused ? '/guard/unpause' : '/guard/pause';
      const promptText = isPaused
        ? 'Allow payments again?'
        : 'Stop all payments now?';
      if (!confirm(promptText)) return;
      try {
        actionBtn.disabled = true;
        await api(endpoint, { method: 'POST' });
        feedback.replaceChildren(h('p', { class: 'good' }, isPaused ? 'Payments are allowed again.' : 'All payments are stopped.'));
        setTimeout(() => refresh(), 1000);
      } catch (err) {
        feedback.replaceChildren(errorPanel(err));
      } finally {
        actionBtn.disabled = false;
      }
    },
  }, isPaused ? 'Allow payments again' : 'Stop all payments');

  return panel(
    'Emergency stop',
    lede(
      'Stops all manual and automatic payments until you allow them again.',
    ),
    h('p', {}, isPaused ? badge('Payments are stopped', 'bad') : badge('Payments are allowed', 'good')),
    can('operate')
      ? h('div', { class: 'credentials' }, actionBtn)
      : h('p', { class: 'muted' }, 'Only operators can do this.'),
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
