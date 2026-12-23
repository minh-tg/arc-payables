import { actionButton, api, badge, deploymentContext, formatAmount, formatDate, h, humanizeCode, refresh, shortHash, table } from './app.js';

const MAX_CHARACTERS = 200000;
const count = (number, one, many = `${one}s`) => `${number} ${number === 1 ? one : many}`;

// The DOM writes null as text, so children that are left out have to be removed.
export function fill(node, ...children) {
  node.replaceChildren(...children.filter(Boolean));
}

function problemList(preview) {
  return [
    h('p', { class: 'warn-text' }, `${count(preview.problems.length, 'problem')} found. Nothing was imported. Correct the file and choose it again.`),
    table(['Line', 'Column', 'What to correct'], preview.problems.map((problem) => h('tr', {},
      h('td', {}, String(problem.line)), h('td', { class: 'mono' }, problem.column || 'Whole row'), h('td', {}, problem.message)))),
  ];
}

function rowTable(preview) {
  return table(['Invoice', 'Supplier', `Amount (${preview.currency})`, 'Due', 'Supplier wallet'], preview.rows.map((row) => h('tr', {},
    h('td', {}, row.invoice_number, row.already_imported ? h('div', { class: 'muted' }, 'Already imported') : null),
    h('td', {}, row.supplier),
    h('td', { class: 'num' }, formatAmount(row.amount)),
    h('td', {}, formatDate(row.due_date)),
    h('td', {}, row.supplier_wallet ? h('span', { class: 'mono', title: row.supplier_wallet }, shortHash(row.supplier_wallet), ' ') : null,
      row.wallet_verified ? badge('Verified', 'good') : badge(row.supplier_wallet ? 'Not verified' : 'No wallet', 'warn')))));
}

export function previewNotes(preview) {
  const notes = [];
  if (preview.new) notes.push('Most of these will wait for a reviewer, because a list has no purchase orders or receipts to check against.');
  if (preview.without_verified_wallet) notes.push(`${count(preview.without_verified_wallet, 'invoice')} without a verified wallet will be checked but cannot be paid. To change that, fill in supplier_wallet and write yes under wallet_verified.`);
  if (preview.changed_suppliers.length) notes.push(`This file changes the wallet or its verification for: ${preview.changed_suppliers.join(', ')}.`);
  if (preview.to_recheck) notes.push(`${count(preview.to_recheck, 'invoice')} already here will be checked again.`);
  if (preview.already_imported) notes.push(`${count(preview.already_imported, 'invoice is', 'invoices are')} already here and will not be added again.`);
  if (preview.ignored_columns.length) notes.push(`Columns not used: ${preview.ignored_columns.join(', ')}.`);
  return notes;
}

export function csvImportForm() {
  const status = h('div', { role: 'status', 'aria-live': 'polite' });
  const preview = h('div', {});
  const file = h('input', { type: 'file', accept: '.csv,text/csv' });
  file.addEventListener('change', () => { status.replaceChildren(); preview.replaceChildren(); });

  const showResult = (result) => {
    const states = Object.entries(result.states).map(([state, number]) => `${number} ${humanizeCode(state).toLowerCase()}`).join(', ');
    fill(status,
      h('p', {}, `${count(result.imported, 'invoice')} imported and checked.${result.rechecked ? ` ${result.rechecked} checked again.` : ''} Result: ${states || 'nothing changed'}.`),
      result.failed.length ? h('p', { class: 'warn-text' }, `${count(result.failed.length, 'row')} not imported:`) : null,
      result.failed.length ? h('ul', { class: 'tight' }, result.failed.map((row) => h('li', {}, `Line ${row.line}, ${row.invoice_number}: ${row.message}`))) : null,
      h('div', { class: 'action-row' }, h('button', { type: 'button', class: 'btn-primary', onclick: () => refresh() }, 'Show them in the queue')),
    );
    preview.replaceChildren();
    file.value = '';
  };

  const check = actionButton('Check file', async () => {
    preview.replaceChildren();
    const chosen = file.files[0];
    if (!chosen) throw new Error('Choose a CSV file first.');
    if (chosen.size > MAX_CHARACTERS) throw new Error('This file is too large. Split it into smaller files.');
    const content = await chosen.text();
    const result = await api('/invoices/csv', { method: 'POST', body: { content } });
    // Another file may have been chosen while this one was being checked.
    if (file.files[0] !== chosen) return;
    if (!result.ready) {
      fill(status, ...problemList(result));
      return;
    }
    const changes = result.new || result.changed_suppliers.length || result.to_recheck;
    fill(status, h('p', {}, `No problems found in ${count(result.rows.length, 'invoice')}. Nothing has been imported yet.`));
    const label = result.new ? `Import ${count(result.new, 'invoice')}` : result.changed_suppliers.length ? 'Update suppliers' : 'Check again';
    fill(preview,
      h('ul', { class: 'tight' }, previewNotes(result).map((note) => h('li', {}, note))),
      rowTable(result),
      changes ? h('div', { class: 'action-row' }, actionButton(label, async () => {
        showResult(await api('/invoices/csv', { method: 'POST', body: { content, plan_id: result.plan_id } }));
      }, status, { class: 'btn-primary', 'data-action': 'import-csv' })) : null,
    );
  }, status, { 'data-action': 'check-csv' });

  const section = h('div', { class: 'form-section', hidden: true },
    h('h3', {}, 'Upload a list of your invoices'),
    h('p', { class: 'muted' }, 'A CSV file with invoice_number, supplier, amount and due_date. You see every row before anything is imported, and payments here are simulated. ',
      h('a', { href: 'payables-template.csv', download: 'payables-template.csv' }, 'Download the template')),
    h('div', { class: 'credentials form-row', style: 'margin-top: 8px;' }, h('label', { class: 'field' }, h('span', {}, 'CSV file'), file), check),
    status, preview,
  );
  // Only a deployment where everything is simulated takes a file.
  deploymentContext().then((deployment) => { section.hidden = !deployment.csv_import_available; }).catch(() => {});
  return section;
}
