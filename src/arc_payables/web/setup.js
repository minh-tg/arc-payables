// What this deployment still needs, and what breaks without it. Read-only: the console never writes
// a setting, because credentials belong in the environment and secret files rather than in a page
// reachable with one shared API key.

import { api, badge, can, collapsible, concept, errorPanel, h, lede, panel, plainWords, refresh, registerView, sectionHeading, table } from './app.js';

function stateBadge(state) {
  if (state === 'set') return badge('set', 'good');
  if (state === 'demo_default') return badge('demo example', 'warn');
  if (state === 'not_needed') return badge('not needed here', '');
  if (state === 'off') return badge('off', 'warn');
  return badge('missing', 'bad');
}

async function renderSetup(root) {
  const data = await api('/setup');
  root.append(sectionHeading({ title: 'Setup' }));

  const stages = [
    ['Connect the accounting system', 'Check that invoices, supplier wallets and accounts arrive correctly. Demo records do not test this.'],
    ['Verify the supplier destination', 'Someone has to verify each supplier wallet in ERPNext. The address on an invoice does not count.'],
    ['Check policy & deployment limits', 'Look at the reserve, the screening and the contract limits. Then run the live checks below.'],
    ['Preview, then explicitly confirm', 'Evaluate one invoice in the queue and fix what blocks it. Check the amount and the payee, pay it, and look up the ledger entry.'],
  ];
  root.append(panel('First-payment checklist',
    h('p', { class: 'muted' }, 'Do these in order before the first real payment.'),
    h('ol', { class: 'setup-stages' }, stages.map(([title, description], index) => h('li', {}, h('span', { class: 'step-number' }, index + 1), h('div', {}, h('h3', {}, title), h('p', {}, description))))),
    h('a', { class: 'btn', href: '#/queue' }, 'Preview invoice decisions'),
  ));

  root.append(
    panel(
      'Configuration',
      lede(
        'Each missing setting turns off part of the system. The tables below say which part.',
      ),
      h(
        'p',
        {},
        data.ready
          ? badge('every setting this deployment needs is present', 'good')
          : badge(`${data.missing.length} setting(s) missing`, 'bad'),
      ),
      h(
        'dl',
        { class: 'facts' },
        h('dt', {}, 'Missing'),
        h('dd', {}, data.missing.join(', ') || 'none'),
        h('dt', {}, 'Still a demo example'),
        h('dd', {}, data.demo_defaults.join(', ') || 'none'),
      ),
      h(
        'p',
        { class: 'muted' },
        'Secrets only show as set or missing. URLs show only the host, because the rest can contain a token.',
      ),
    ),
  );

  for (const group of data.groups) {
    const rows = group.requirements.map((item) =>
      h(
        'tr',
        {},
        h('td', { class: 'mono' }, item.env),
        h('td', {}, stateBadge(item.state), plainWords('setup', item.state)),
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
        table(['Setting', 'State', 'Value', 'What breaks without it'], rows),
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
                  h('summary', {}, `Full chain and guard report (${check.findings.length} lines)`),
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
        'Connects to the accounting system and the chain and compares them with your settings. The ', concept('guard', 'guard'), ' is the contract that limits payments.',
      ),
      h(
        'p',
        { class: 'muted' },
        'It only reads. The chain check covers the guard address, its signer, its token, every limit and the wallet balance.',
      ),
      can('operate')
        ? h('div', { class: 'credentials' }, run)
        : h('p', { class: 'muted' }, 'Running live checks needs the operator role. The inventory above is read-only and always available.'),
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
        ? 'Resume on-chain payment settlements?'
        : 'Emergency halt: Pause the payment guard to reject all settlements immediately?';
      if (!confirm(promptText)) return;
      try {
        actionBtn.disabled = true;
        await api(endpoint, { method: 'POST' });
        feedback.replaceChildren(h('p', { class: 'good' }, isPaused ? 'Guard resumed successfully.' : 'Guard paused successfully. Payments halted.'));
        setTimeout(() => refresh(), 1000);
      } catch (err) {
        feedback.replaceChildren(errorPanel(err));
      } finally {
        actionBtn.disabled = false;
      }
    },
  }, isPaused ? 'Resume payments (unpause guard)' : 'Emergency stop (pause guard)');

  return panel(
    'Emergency controls',
    lede(
      'Pausing the contract stops all payments through it, manual and automatic. The limits stay as they are.',
    ),
    h('p', {}, isPaused ? badge('Guard is currently paused; payments halted', 'bad') : badge('Guard is active', 'good')),
    can('operate')
      ? h('div', { class: 'credentials' }, actionBtn)
      : h('p', { class: 'muted' }, 'Pausing or unpausing the guard requires the operator role.'),
    feedback,
  );
}

// Provisioning creates accounts, roles and sandbox documents in ERPNext. The console does not apply it:
// the preview is read-only, and applying is a deliberate command-line step on a disposable sandbox.
function provisioningPanel() {
  return panel(
    'ERPNext provisioning',
    lede(
      'Creates the sandbox company, roles and demo documents in ERPNext. This runs on the command line because it writes to your accounting system.',
    ),
    h('p', { class: 'muted' }, 'Preview first. Without --apply the command only reads and prints what it would create:'),
    h('pre', {}, "uv run arc-payables-erpnext-bootstrap --company 'Arc Demo Inc' --wallet <supplier wallet> --quantity 1 --rate 0.01 --invoice-reference <reference>"),
    h('p', { class: 'muted' }, 'Add --apply only when the preview shows exactly what you intend. Credentials come from the environment, never from the command line.'),
  );
}

registerView('setup', renderSetup);
