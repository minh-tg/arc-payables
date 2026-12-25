import { actionButton, api, apiPage, badge, can, collapsible, concept, h, humanizeCode, nextStep, panel, refresh, registerView, sectionHeading, stateLabel, stateTone, table, formatDate, formatTimestamp, money } from './app.js';
import { csvImportForm } from './csvimport.js';

// Two ways in. Importing adopts the accounting record, which is the normal route. Recording a document
// holds it until a person links it to a payable, because a captured document is not a payable.
function addPayablePanel() {
  const feedback = h('div', { role: 'status', 'aria-live': 'polite' });

  const importId = h('input', { type: 'text', maxlength: '140', autocomplete: 'off', placeholder: 'ACC-PINV-2026-00007' });
  const importButton = actionButton('Import', async () => {
    const external = importId.value.trim();
    if (!external) throw new Error('Enter a purchase invoice number from ERPNext.');
    const created = await api('/invoices/import', { method: 'POST', body: { external_invoice_id: external } });
    window.location.hash = `#/invoice/${encodeURIComponent(created.invoice.id)}`;
  }, feedback, { class: 'btn-primary' });

  const fields = {
    supplier_id: h('input', { type: 'text', maxlength: '140', autocomplete: 'off' }),
    invoice_number: h('input', { type: 'text', maxlength: '140', autocomplete: 'off' }),
    invoice_date: h('input', { type: 'date' }),
    due_date: h('input', { type: 'date' }),
    amount: h('input', { type: 'text', inputmode: 'decimal', placeholder: '0.01', autocomplete: 'off' }),
  };
  const labels = {
    supplier_id: 'Supplier ID', invoice_number: 'Invoice number', invoice_date: 'Invoice date',
    due_date: 'Due date', amount: 'Amount (USDC)',
  };
  const recordButton = actionButton('Add invoice', async () => {
    const body = { currency: 'USDC' };
    for (const key of Object.keys(fields)) body[key] = fields[key].value.trim();
    const missing = Object.keys(fields).filter((key) => !body[key]).map((key) => labels[key]);
    if (missing.length) throw new Error(`Fill in: ${missing.join(', ')}.`);
    const created = await api('/invoices', { method: 'POST', body });
    window.location.hash = `#/invoice/${encodeURIComponent(created.invoice.id)}`;
  }, feedback);

  return collapsible(
    'Add an invoice',
    csvImportForm(),
    h('h3', {}, 'Import from ERPNext'),
    h('p', { class: 'muted' }, 'Copies the amount and lines from ERPNext.'),
    h('div', { class: 'credentials form-row' }, h('label', { class: 'field' }, h('span', {}, 'Purchase invoice number'), importId), importButton),
    h('h3', {}, 'Type in an invoice'),
    h('p', { class: 'muted' }, 'For an invoice that is not in ERPNext yet. It cannot be paid until you link it to a bill there.'),
    h('div', { class: 'form-grid' }, Object.keys(fields).map((key) => h('label', { class: 'field' }, h('span', {}, labels[key]), fields[key]))),
    h('div', { class: 'credentials' }, recordButton),
    feedback,
  );
}

// How many invoices the queue shows, and the total when it was read, so a re-render on the same view
// (Evaluate, Refresh) keeps the rows the reader loaded. The count is raised when Show more is pressed,
// so a re-render mid-load still loads that page. Opening another view starts again from one page.
const PAGE = 50;
let queueShown = { count: PAGE, total: null };
window.addEventListener('hashchange', () => { queueShown = { count: PAGE, total: null }; });

// The newest invoices. The list is newest first and only ever grows at the top, so keeping the same
// rows means loading as many as before plus however many arrived since.
async function loadInvoices({ count, total }) {
  const first = await apiPage(`/invoices?limit=${Math.min(count, 500)}`);
  const items = [...first.items];
  const target = count + (total === null ? 0 : Math.max(0, (first.total ?? total) - total));
  let next = first.next;
  while (next && items.length < target) {
    const page = await apiPage(`/invoices?limit=${Math.min(target - items.length, 500)}&cursor=${encodeURIComponent(next)}`);
    items.push(...page.items);
    next = page.next;
  }
  return { items, next, total: first.total };
}

// Which invoices the list shows. A paid invoice that is not booked yet is on both lists: the money is out
// and someone still has to book it. One that is only waiting for its due date asks nothing of anyone.
const TO_DO = ['RECEIVED', 'EVIDENCE_CHECKING', 'ELIGIBLE', 'HELD', 'ESCALATED', 'CONFIRMED', 'ERP_PENDING', 'FAILED', 'NEEDS_RECONCILIATION'];
const TABS = [
  ['all', 'All', () => true],
  // A rejection does not settle a payment that already exists: it still has to be checked or booked.
  ['todo', 'To do', ({ state, rejected, payment }) => (!rejected || (payment && payment.state !== 'FAILED')) && TO_DO.includes(state)],
  ['ready', 'Ready to pay', ({ state, rejected }) => !rejected && state === 'ELIGIBLE'],
  ['paid', 'Paid', ({ state }) => ['CONFIRMED', 'ERP_PENDING', 'ERP_RECORDED'].includes(state)],
];
export function tabsOf(item) {
  return TABS.filter(([, , matches]) => matches(item)).map(([key]) => key);
}
// Kept while the page re-renders after Run checks or Refresh, and back to All on another page.
let chosenTab = 'all';
window.addEventListener('hashchange', () => { chosenTab = 'all'; });

async function renderQueue(root) {
  // The invoice list is paged: 50 at a time, newest first, and more on request.
  const [plan, first, history] = await Promise.all([api('/plan'), loadInvoices(queueShown), api('/plans')]);
  const invoices = [...first.items];
  let nextCursor = first.next;
  const total = first.total ?? invoices.length;
  // A render that finishes after the reader left must not undo the reset made on leaving.
  if (window.location.hash.startsWith('#/queue')) queueShown = { count: Math.max(invoices.length, PAGE), total };
  // Names read better than ids. /suppliers reads the accounting system per supplier, so the queue
  // renders with ids first and fills names in when that answer arrives, never waiting on it.
  const supplierCells = [];
  const supplierCell = (id) => {
    const cell = h('td', {}, id || '—');
    if (id) supplierCells.push([cell, id]);
    return cell;
  };
  // Read once per render and reused for every page, so Show more never asks the accounting system again.
  let namesRequest = null;
  const fillSupplierNames = () => {
    namesRequest ??= api('/suppliers').then((suppliers) => new Map((suppliers || []).map((item) => [item.supplier_id, item.name]))).catch(() => new Map());
    const pending = supplierCells.splice(0);
    namesRequest.then((names) => {
      for (const [cell, id] of pending) {
        if (names.get(id) && cell.isConnected) cell.replaceChildren(names.get(id));
      }
    });
  };
  // The plan runs a live, read-only decision for every invoice. One nobody has evaluated yet is a
  // preview, and its row says so; /plan lists those ids, whichever page they would sit on.
  const unevaluated = new Set(plan.unevaluated || []);
  const addPanel = can('operate') ? addPayablePanel() : null;
  root.append(sectionHeading({ title: 'Invoices', trailing: addPanel && h('button', { onclick: () => {
    addPanel.open = true;
    addPanel.scrollIntoView({ block: 'start' });
    addPanel.querySelector('summary').focus({ preventScroll: true });
  } }, 'Add an invoice') }));

  const feedback = h('div', { role: 'status', 'aria-live': 'polite' });
  const evaluate = async (invoiceId) => {
    // Read the place at the press, before any earlier Evaluate can swap the view for Loading….
    const y = window.scrollY;
    const view = window.location.hash;
    await api(`/invoices/${encodeURIComponent(invoiceId)}/evaluate`, { method: 'POST' });
    // The whole view re-renders so the pay order reflects the new decision; keep the reader's place.
    // refresh() can take a while on a large ledger; if the reader has moved to another view by then,
    // leave that view where it is.
    await refresh();
    if (window.location.hash === view) window.scrollTo(0, y);
  };

  // Once an invoice is evaluated, its row leads to what comes next. Evaluating again is on the invoice.
  const nextLink = (id, state) => {
    const href = `#/invoice/${encodeURIComponent(id)}`;
    if (state === 'ELIGIBLE' && can('pay')) return h('a', { class: 'btn btn-primary', href }, 'Pay');
    return h('a', { class: 'btn', href }, state === 'ESCALATED' ? 'Review' : 'Open');
  };

  const invoiceRow = ({ invoice, state, payment, rejected }) =>
    h(
      'tr',
      { 'data-tabs': tabsOf({ state, rejected, payment }).join(' ') },
      h(
        'td',
        {},
        h('a', { href: `#/invoice/${encodeURIComponent(invoice.id)}`, style: 'font-weight: 500;' }, invoice.invoice_number || invoice.id),
      ),
      supplierCell(invoice.supplier_id),
      h('td', { class: 'date', title: invoice.due_date || null }, formatDate(invoice.due_date)),
      h('td', { class: 'num' }, money(invoice.amount)),
      h('td', {}, badge(stateLabel(state, payment), stateTone(state))),
      h(
        'td',
        {},
        payment
          ? h('a', { class: 'btn', href: `#/invoice/${encodeURIComponent(invoice.id)}` }, 'See payment')
          : rejected
          ? h('a', { class: 'btn', href: `#/invoice/${encodeURIComponent(invoice.id)}` }, 'Open')
          // Without a payment, NEEDS_RECONCILIATION means the evaluation itself failed and can be tried again.
          : ['RECEIVED', 'EVIDENCE_CHECKING', 'NEEDS_RECONCILIATION'].includes(state)
          ? can('operate')
            ? actionButton('Run checks', () => evaluate(invoice.id), feedback)
            : h('span', { class: 'muted' }, 'Only operators can run checks')
          : nextLink(invoice.id, state),
      ),
    );

  const headers = ['Invoice', 'Supplier', 'Due', 'Amount', 'Status', ''];
  const invoiceTable = table(headers, invoices.map(invoiceRow));
  const tabs = h('div', { class: 'tabs', role: 'group', 'aria-label': 'Filter invoices' });
  const tabNote = h('p', { class: 'muted' });
  const showTab = (key) => {
    chosenTab = key;
    const rows = [...invoiceTable.querySelectorAll('tbody tr')];
    for (const row of rows) row.hidden = !row.dataset.tabs?.split(' ').includes(key);
    // The list loads in pages, so a count over the loaded rows is only the real one once all are here.
    const complete = invoices.length >= total;
    tabs.replaceChildren(...TABS.map(([name, label, matches]) => h('button', {
      'aria-pressed': String(name === key),
      onclick: () => { showTab(name); tabs.querySelector('[aria-pressed="true"]').focus(); },
    }, complete ? `${label} ${invoices.filter(matches).length}` : label)));
    const empty = rows.length > 0 && rows.every((row) => row.hidden);
    invoiceTable.hidden = empty;
    tabNote.replaceChildren(
      !complete && key !== 'all' ? `This only looks through the newest ${invoices.length} invoices. Show more to include older ones.`
        : empty ? 'No invoices here.' : '');
    tabNote.hidden = !tabNote.textContent;
  };
  const more = h('div', { class: 'action-row' });
  // Its own live region: sharing the Evaluate one would let a finished page erase a failed evaluation.
  const pageStatus = h('div', { role: 'status', 'aria-live': 'polite', class: 'muted' });
  const showMore = () => {
    if (!nextCursor) {
      more.replaceChildren(invoices.length < total ? h('p', { class: 'muted' }, `${invoices.length} of ${total} shown.`) : '');
      return;
    }
    more.replaceChildren(
      actionButton(`Show ${Math.min(PAGE, total - invoices.length)} more`, async () => {
        const before = queueShown;
        const wanted = { count: invoices.length + PAGE, total };
        queueShown = wanted;
        let page;
        try {
          page = await apiPage(`/invoices?limit=${PAGE}&cursor=${encodeURIComponent(nextCursor)}`);
        } catch (error) {
          // Undo only this press: leaving the queue or an Evaluate may have set a newer count since.
          if (queueShown === wanted) queueShown = before;
          throw error;
        }
        // An Evaluate may have re-rendered the queue meanwhile; it loaded this page itself.
        if (!invoiceTable.isConnected) return;
        invoices.push(...page.items);
        nextCursor = page.next;
        queueShown = { count: invoices.length, total };
        // Only the new rows are built; table() labels their cells for the narrow layout, and they
        // move into the existing body so the rows already shown keep their filled-in names.
        const added = table(headers, page.items.map(invoiceRow));
        const newRows = page.items.length ? [...added.querySelectorAll('tbody tr')] : [];
        invoiceTable.querySelector('tbody').append(...newRows);
        // The pressed button is replaced below. Move focus on only if the reader has not taken it
        // somewhere else meanwhile, such as a field they started typing in.
        const active = document.activeElement;
        const keepsFocus = active && active !== document.body && !more.contains(active);
        showMore();
        showTab(chosenTab);
        fillSupplierNames();
        if (!keepsFocus) newRows.find((row) => !row.hidden)?.querySelector('a')?.focus();
        pageStatus.replaceChildren(`${newRows.length} more invoices. ${invoices.length} of ${total} shown.`);
      }, pageStatus),
      h('span', { class: 'muted' }, ` ${invoices.length} of ${total} shown`),
    );
  };
  showMore();

  if (total === 0) {
    const setup = await api('/setup').catch(() => null);
    // The guided demo is offered to operators only, like the import form.
    const demo = Boolean(setup?.deployment?.demo_available) && can('operate');
    root.append(panel('No invoices yet',
      h('p', {}, can('operate')
        ? 'Import one under Add an invoice, or turn on automatic runs to bring in all open bills from ERPNext.'
        : 'An operator can import them from ERPNext.'),
      setup?.deployment?.csv_import_available && can('operate') ? h('p', {}, 'No ERPNext? Upload a CSV file under Add an invoice.') : null,
      demo ? h('p', { class: 'muted' }, 'To try it out, load the two example invoices on the Overview.') : null,
      demo ? h('a', { class: 'btn', href: '#/overview' }, 'Open overview') : null,
    ));
  } else {
    root.append(h('section', { class: 'card', 'aria-label': 'Invoices' }, tabs, tabNote, invoiceTable, more, pageStatus, feedback));
    showTab(chosenTab);
  }

  const orderedRows = plan.ordered.map((entry, index) =>
    h(
      'tr',
      {},
      h('td', {}, String(index + 1)),
      h('td', {}, h('a', { href: `#/invoice/${encodeURIComponent(entry.invoice_id)}` }, entry.invoice_number)),
      supplierCell(entry.supplier_id),
      h('td', { class: 'num' }, money(entry.amount_usdc)),
      h('td', {}, (entry.reasons || []).map(humanizeCode).join(', ') || '—'),
      h('td', { class: 'num' }, money(entry.projected_balance_usdc)),
      h('td', {}, entry.reason, unevaluated.has(entry.invoice_id) ? h('p', { class: 'muted' }, 'Preview. Run its checks before paying.') : null),
    ),
  );

  const excludedRows = plan.excluded.map((entry) =>
    h(
      'tr',
      {},
      h('td', {}, h('a', { href: `#/invoice/${encodeURIComponent(entry.invoice_id)}` }, entry.invoice_number)),
      h('td', { class: 'num' }, money(entry.amount_usdc)),
      h('td', {}, entry.decision_action ? badge(entry.decision_action, stateTone(entry.decision_action)) : '—'),
      h('td', {}, entry.reason, nextStep('decisions', entry.decision_action)),
    ),
  );
  // Closed at first: it lists the invoices above a second time, by pay order and by what holds them.
  if (total) root.append(collapsible(`Pay order (${orderedRows.length}) and not payable now (${excludedRows.length})`,
    h('h3', {}, 'Pay in this order'),
    table(['#', 'Invoice', 'Supplier', 'Amount', 'Why first', 'Balance after', 'Details'], orderedRows),
    h('h3', {}, 'Not payable now'),
    table(['Invoice', 'Amount', 'Status', 'Reason'], excludedRows),
  ));
  if (addPanel) root.append(addPanel);

  const capacity = h(
    'div',
    {},
    h('h3', {}, 'Available money'),
    h(
      'p',
      { class: 'muted' },
      'The balance minus the reserve. Only invoices that would pass the checks are planned.',
    ),
      h(
        'dl',
        { class: 'facts' },
        h('dt', {}, 'Balance'),
        h('dd', {}, money(plan.balance_usdc)),
        h('dt', {}, concept('reserve_floor', 'Reserve')),
        h('dd', {}, money(plan.reserve_floor_usdc)),
        h('dt', {}, 'Available'),
        h('dd', {}, money(plan.spendable_usdc)),
        h('dt', {}, 'Planned payments'),
        h('dd', {}, money(plan.planned_spend_usdc)),
        h('dt', {}, 'Ordered by'),
        h('dd', {}, plan.ordered_by),
      ),
      h('p', { class: 'muted' }, plan.rationale),
      plan.deliberations.length
        ? h(
            'details',
            {},
            h('summary', {}, `Language model log (${plan.deliberations.length})`),
            h(
              'ul',
              { class: 'tight' },
              plan.deliberations.map((item) =>
                h(
                  'li',
                  {},
                  `${item.task || item.layer} · ${item.outcome}${item.model ? ` · ${item.model}` : ''}${
                    item.prompt_sha256 ? ` · prompt ${item.prompt_sha256.slice(0, 12)}` : ''
                  }`,
                ),
              ),
            ),
          )
        : null,
  );

  const labels = {
    recorded: ['Result unknown', 'warn'], executed: ['Tried to pay', ''],
    invalidated: ['Planned again', 'warn'], deferred: ['Postponed', 'warn'],
    failed: ['Stopped by an error', 'bad'], empty: ['Nothing to pay', ''],
  };
  const historyRows = history.plans.map((record) => {
    const saved = record.plan;
    const outcome = record.outcome || {};
    const [label, tone] = labels[record.status] || [record.status, ''];
    const chosen = saved.ordered.find((entry) => entry.invoice_id === outcome.invoice_id);
    return h('tr', {},
      h('td', {}, formatTimestamp(record.created_at)),
      h('td', {}, badge(label, tone), h('p', { class: 'muted' }, outcome.reason || 'No result was saved.')),
      h('td', {}, saved.ordered_by),
      h('td', {}, outcome.invoice_id
        ? h('a', { href: `#/invoice/${encodeURIComponent(outcome.invoice_id)}` }, chosen?.invoice_number || outcome.invoice_id)
        : '—'),
      h('td', {}, humanizeCode(outcome.confirmation_status) || '—', outcome.erp_status ? h('p', { class: 'muted' }, `Booking: ${humanizeCode(outcome.erp_status)}`) : null),
      h('td', {}, h('details', {},
        h('summary', {}, 'Plan details'),
        h('p', {}, saved.rationale),
        h('p', {}, `Balance: ${money(saved.balance_usdc)} · Reserve: ${money(saved.reserve_floor_usdc)} · Planned: ${money(saved.planned_spend_usdc)}`),
        h('ol', { class: 'tight' }, saved.ordered.map((entry) => h('li', {},
          h('a', { href: `#/invoice/${encodeURIComponent(entry.invoice_id)}` }, entry.invoice_number),
          ` · ${money(entry.amount_usdc)} · ${entry.reason}`))),
        saved.excluded.length ? h('p', {}, 'Left out: ', saved.excluded.map((entry) => `${entry.invoice_number}: ${entry.reason}`).join('; ')) : null,
        h('p', { class: 'muted' }, `ID ${record.id} · hash ${record.digest}`),
        saved.deliberations.length ? h('p', { class: 'muted' }, saved.deliberations.map((item) =>
          `${item.outcome}${item.model ? ` · ${item.model}` : ''}${item.latency_ms !== undefined ? ` · ${item.latency_ms} ms` : ''}`).join('; ')) : null,
      )),
    );
  });
  root.append(collapsible('How the pay order is chosen',
    capacity,
    h('h3', {}, 'Past pay plans'),
    h('p', { class: 'muted' }, 'With automatic payments on, each plan pays the first invoice and is then made again.'),
    historyRows.length ? table(['When', 'Result', 'Ordered by', 'Invoice', 'Payment', 'Details'], historyRows)
      : h('p', { class: 'muted' }, 'No pay plans saved yet.'),
  ));
  fillSupplierNames();
}

registerView('queue', renderQueue);
