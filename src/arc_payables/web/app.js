// Shared shell for the operator console: API client, DOM helpers, and the router.
//
// No build step and no framework on purpose. The console is a thin, auditable view over the
// documented API, and anything it shows can also be fetched with curl.
//
// Everything derived from invoice text, supplier names or policy details is inserted as a text
// node, never as markup: invoice content is untrusted input and this page renders it.

const KEY_STORAGE = 'arc_payables.apiKey';
const APPROVAL_STORAGE = 'arc_payables.approvalToken';
const THEME_STORAGE = 'arc_payables.theme';
const GUIDE_STORAGE = 'arc_payables.guide';

// Identity tokens never enter JavaScript storage. Only the short-lived CSRF proof
// and server-reported permissions live in memory; the session cookie is HttpOnly.
let staffSession = { mode: 'demo', permissions: [], csrf: null, identity: null };
export function usesOIDC() { return staffSession.mode === 'oidc'; }
export function can(permission) { return usesOIDC() ? staffSession.permissions.includes(permission) : ['demo', 'testnet_tokens'].includes(staffSession.mode); }

export async function initializeIdentity() {
  const root = document.getElementById('identity-controls');
  const credentials = document.getElementById('shared-credentials');
  try {
    const response = await fetch('/auth/config', { credentials: 'same-origin', cache: 'no-store' });
    if (!response.ok) throw new Error('Authentication configuration unavailable.');
    const config = await response.json();
    if (!['demo', 'testnet_tokens', 'oidc', 'identity_required'].includes(config.mode)) throw new Error('Unknown authentication mode.');
    staffSession = { mode: config.mode, permissions: [], csrf: null, identity: null };
    if (credentials) credentials.hidden = usesOIDC() || config.mode === 'identity_required';
    if (usesOIDC()) {
      sessionStorage.removeItem(KEY_STORAGE); sessionStorage.removeItem(APPROVAL_STORAGE);
      for (const id of ['api-key', 'approval-token']) { const input = document.getElementById(id); if (input) input.value = ''; }
      const session = await fetch('/auth/session', { credentials: 'same-origin', cache: 'no-store' });
      if (session.ok) {
        const value = await session.json();
        staffSession.permissions = value.permissions || [];
        staffSession.csrf = value.csrf_token;
        staffSession.identity = value.identity;
      }
      if (root) {
        root.replaceChildren();
        if (staffSession.identity) {
          root.append(h('p', { class: 'muted', style: 'overflow-wrap:anywhere' }, 'Signed in: ', staffSession.identity.subject, ' · ', staffSession.identity.roles.join(', ')));
          const logout = h('button', { type: 'button', id: 'identity-logout' }, 'Sign out');
          logout.onclick = async () => {
            try { await api('/auth/logout', { method: 'POST' }); await initializeIdentity(); refresh(); }
            catch (error) { root.append(h('p', { role: 'alert' }, error.message)); }
          };
          root.append(logout);
        } else root.append(h('p', { class: 'muted' }, 'Sign in with your own account. It needs two-factor sign-in and an assigned role.'), h('a', { class: 'btn', href: '/auth/login', id: 'identity-login' }, 'Sign in with SSO'));
      }
    } else if (root) {
      // In demo mode the header already says so; the sidebar only speaks when there is something to know.
      root.replaceChildren(config.mode === 'demo' ? ''
        : h('p', { class: 'muted' }, config.mode === 'testnet_tokens' ? 'Everyone shares one key. For testnet only.' : 'Set up single sign-on before connecting a real payment provider.'));
    }
  } catch (error) {
    staffSession = { mode: 'unavailable', permissions: [], csrf: null, identity: null };
    if (credentials) credentials.hidden = true;
    if (root) root.replaceChildren(h('p', { role: 'alert' }, 'Sign-in is not available. Reload the page to try again.'));
  }
}

export function theme() {
  return sessionStorage.getItem(THEME_STORAGE) || document.documentElement.dataset.theme || 'light';
}

export function setTheme(value) {
  const next = value === 'dark' ? 'dark' : 'light';
  document.documentElement.dataset.theme = next;
  try {
    sessionStorage.setItem(THEME_STORAGE, next);
  } catch {
    /* session storage may be unavailable; the page still holds the choice */
  }
  return next;
}

export function apiKey() {
  return sessionStorage.getItem(KEY_STORAGE) || '';
}

// Guided mode. A first-time operator may never have held a stablecoin, so a new session opens with
// the explanations switched on: a plain lede on each view, and every domain term underlined so it
// can be read where it stands. Turning it off is remembered for the tab, because a reader who has
// learned the words should not have to dismiss them again on every screen.
export function guided() {
  try {
    return sessionStorage.getItem(GUIDE_STORAGE) !== 'off';
  } catch {
    return true;
  }
}

export function setGuided(value) {
  const next = value === true;
  try {
    sessionStorage.setItem(GUIDE_STORAGE, next ? 'on' : 'off');
  } catch {
    /* session storage may be unavailable; the page still holds the choice for this render */
  }
  return next;
}

/** The definition of one domain term, in the backend's words, or empty until they have loaded. */
export function conceptText(code) {
  const entry = (explanations.concepts && explanations.concepts[code]) || null;
  return entry && entry.plain ? entry.plain : '';
}

/** What the backend suggests reading next for that term, when it wrote something. */
export function conceptAction(code) {
  const entry = (explanations.concepts && explanations.concepts[code]) || null;
  return entry && entry.action ? entry.action : '';
}

export function setApiKey(value) {
  sessionStorage.setItem(KEY_STORAGE, value || '');
}

export function approvalToken() {
  return sessionStorage.getItem(APPROVAL_STORAGE) || '';
}

export function setApprovalToken(value) {
  sessionStorage.setItem(APPROVAL_STORAGE, value || '');
}

function uuid4() {
  // Idempotency keys are UUID v4 on the server side; the create endpoints require one.
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (char) => {
    const random = (Math.random() * 16) | 0;
    const value = char === 'x' ? random : (random & 0x3) | 0x8;
    return value.toString(16);
  });
}

export class ApiError extends Error {
  constructor(status, detail) {
    // The code stays in `detail` for the program. A person reads the sentence.
    super(detail && detail.message ? String(detail.message) : `HTTP ${status}: ${JSON.stringify(detail)}`);
    this.status = status;
    this.detail = detail;
  }
}

// A page and the frame around it often ask for the same thing at the same moment. They share one request,
// and each parses its own copy. A write ends the sharing, so a read after it never gets an older answer.
// Only a request from the last second is shared: one that never answers must not hold up the next attempt.
const SHARED_FOR_MS = 1000;
const reading = new Map();
function send(path, options) {
  const request = async () => {
    const response = await fetch(path, options);
    return { response, text: await response.text() };
  };
  if (options.method !== 'GET') {
    reading.clear();
    return request().finally(() => reading.clear());
  }
  const key = JSON.stringify([path, options.headers]);
  const current = reading.get(key);
  if (current && performance.now() - current.at < SHARED_FOR_MS) return current.pending;
  const entry = { at: performance.now() };
  entry.pending = request().finally(() => { if (reading.get(key) === entry) reading.delete(key); });
  reading.set(key, entry);
  return entry.pending;
}

// Who is signed in, or null where people share the same keys.
export function signedInAs() { return usesOIDC() ? staffSession.identity?.subject || null : null; }

export async function api(path, { method = 'GET', body = null, approval = false, withHeaders = false } = {}) {
  if (!['demo', 'testnet_tokens', 'oidc'].includes(staffSession.mode)) throw new ApiError(503, { code: 'identity_required', message: 'Sign-in is not available or not set up yet.' });
  const headers = { Accept: 'application/json' };
  if (!usesOIDC() && apiKey()) headers['X-API-Key'] = apiKey();
  if (usesOIDC() && method !== 'GET') {
    if (!staffSession.csrf) throw new ApiError(401, { code: 'identity_required', message: 'Sign in with SSO before taking this action.' });
    headers['X-CSRF-Token'] = staffSession.csrf;
  }
  if (approval && !usesOIDC()) {
    if (!approvalToken()) {
      throw new ApiError(0, {
        code: 'approval_token_required',
        message: 'This needs an approval token. Add it under Access keys in the menu.',
      });
    }
    headers['X-Approval-Token'] = approvalToken();
  }
  const options = { method, headers, credentials: 'same-origin', cache: 'no-store' };
  if (body !== null) {
    headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  if (method === 'POST') headers['Idempotency-Key'] = uuid4();
  const { response, text } = await send(path, options);
  let payload = null;
  try {
    payload = text ? JSON.parse(text) : null;
  } catch {
    payload = { code: 'invalid_response', message: text.slice(0, 200) };
  }
  if (!response.ok) {
    const detail = payload && (payload.detail || payload.error) ? (payload.detail || payload.error) : payload;
    throw new ApiError(response.status, detail);
  }
  return withHeaders ? { payload, headers: response.headers } : payload;
}

// One page of a paged list: its rows, the cursor for the next page (null on the last) and the total.
export async function apiPage(path) {
  const { payload, headers } = await api(path, { withHeaders: true });
  const total = headers.get('X-Total-Count');
  return { items: payload || [], next: headers.get('X-Next-Cursor'), total: total === null ? null : Number(total) };
}

// Money is printed the way a ledger prints it: thousands separators and at least two decimals. USDC has
// six decimals, so a value that needs more than six is shown as received instead of being rounded.
const AMOUNT_FORMAT = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 6 });

export function formatAmount(value) {
  if (value === null || value === undefined || value === '') return '—';
  const text = String(value);
  const decimals = text.split('.')[1];
  const number = Number(value);
  if (!Number.isFinite(number) || (decimals && decimals.length > 6)) return text;
  return AMOUNT_FORMAT.format(number);
}

export function money(value, currency = 'USDC') {
  const text = formatAmount(value);
  return text === '—' ? text : `${text} ${currency}`;
}

// An invoice's amount in USDC, or in its own currency when there is no exchange rate for it.
export function owed(item) {
  return item.amount_usdc == null ? money(item.amount, item.currency) : money(item.amount_usdc);
}

// Without a shortfall. An invoice that could not be counted may still be too much for the balance.
export function enoughBadge(forecast) {
  return forecast.not_counted_invoice_ids?.length ? badge('Enough for the invoices counted', 'warn') : badge('Enough for everything due', 'good');
}

// Says what a total leaves out, or null when it is complete.
export function notCounted(forecast) {
  const count = forecast?.not_counted_invoice_ids?.length || 0;
  if (!count) return null;
  return count === 1 ? '1 invoice without an exchange rate is not counted.' : `${count} invoices without an exchange rate are not counted.`;
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

// A date written 2026-10-22 reads as 22 Oct 2026, so day and month cannot be swapped by a reader.
// "7 days", "36 hours" or "5 minutes": the largest unit that states the length exactly. One is just "day".
export function formatPeriod(seconds) {
  const [size, unit] = [[86400, 'day'], [3600, 'hour'], [60, 'minute'], [1, 'second']].find(([length]) => seconds % length === 0);
  const count = seconds / size;
  return count === 1 ? unit : `${count} ${unit}s`;
}

export function formatDate(value) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value ?? ''));
  if (!match) return value ? String(value) : '—';
  return `${Number(match[3])} ${MONTHS[Number(match[2]) - 1]} ${match[1]}`;
}

// Long hashes and addresses cost a table three lines. The whole value stays in the cell's title.
export function shortHash(value) {
  const text = String(value ?? '');
  return text.length > 20 ? `${text.slice(0, 8)}…${text.slice(-6)}` : text;
}

export function h(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === 'class') node.className = value;
    else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
    else if (key === 'disabled' || key === 'checked' || key === 'hidden') node[key] = true;
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

// A domain term the reader may not know, underlined so it can be read on the spot. This is the
// whole beginner layer: the definition is fetched from the service rather than written here, so the
// console cannot describe the system differently from the way the system behaves.
//
// In normal view the word is plain text again. A reader who knows the vocabulary is not asked to
// walk past an explanation on every line.
export function concept(code, label = code) {
  if (!guided()) return label;
  tipElement(); // aria-describedby must reference a real element even before first interaction.
  return h(
    'span',
    {
      class: 'term',
      'data-concept': code,
      tabindex: '0',
      role: 'button',
      'aria-describedby': TIP_ID,
      'aria-expanded': 'false',
    },
    label,
  );
}

// The plain-language introduction to a view, shown only while the reader is still being walked
// through. Returns nothing in normal view, so callers can append it unconditionally.
export function lede(...children) {
  // An empty fragment, not null: views pass this to root.append(), which writes the text "null".
  if (!guided()) return document.createDocumentFragment();
  return h('p', { class: 'lede' }, ...children);
}

// One popover for the whole page, positioned in the viewport rather than inside a card. A tooltip
// nested in a scrolling table would be clipped by it, and a table is exactly where a reader meets
// an unfamiliar word.
const TIP_ID = 'concept-tip';
let tip = null;
let tipOwner = null;

function tipElement() {
  if (!tip) {
    tip = h(
      'div',
      { class: 'concept-tip', id: TIP_ID, role: 'tooltip', hidden: true },
      h('div', { class: 'concept-tip-plain' }),
      h('div', { class: 'concept-tip-action' }),
    );
    document.body.append(tip);
  }
  return tip;
}

function hideTip() {
  if (tipOwner) tipOwner.setAttribute('aria-expanded', 'false');
  tipOwner = null;
  if (tip) tip.hidden = true;
}

// Draw whatever the reader is currently asking about. Called again when the definitions arrive, so a
// term pointed at during the first moment of a page load is not silently ignored: the request is
// remembered, and it is answered as soon as there are words to answer it with.
function drawTip() {
  if (!tipOwner) return;
  if (!tipOwner.isConnected) {
    // The view was re-rendered out from under the reader.
    hideTip();
    return;
  }
  const plain = conceptText(tipOwner.getAttribute('data-concept'));
  if (!plain) {
    // Still loading, or a genuine gap in the glossary. Keep the request; show nothing meanwhile.
    if (tip) tip.hidden = true;
    tipOwner.setAttribute('aria-expanded', 'false');
    return;
  }
  const node = tipElement();
  node.querySelector('.concept-tip-plain').textContent = plain;
  const action = node.querySelector('.concept-tip-action');
  action.textContent = conceptAction(tipOwner.getAttribute('data-concept'));
  action.hidden = !action.textContent;
  node.hidden = false;
  tipOwner.setAttribute('aria-expanded', 'true');
  placeTip(node, tipOwner);
}

function placeTip(node, owner) {
  const anchor = owner.getBoundingClientRect();
  const box = node.getBoundingClientRect();
  const gap = 8;
  const left = Math.max(gap, Math.min(anchor.left + anchor.width / 2 - box.width / 2, window.innerWidth - box.width - gap));
  const below = anchor.bottom + gap;
  const above = anchor.top - box.height - gap;
  const top = below + box.height <= window.innerHeight - gap || above < gap
    ? Math.min(below, Math.max(gap, window.innerHeight - box.height - gap))
    : above;
  node.style.left = `${Math.round(left)}px`;
  node.style.top = `${Math.round(top)}px`;
}

function showTip(owner) {
  tipOwner = owner;
  drawTip();
}

// Delegated once, on the document, so a re-rendered view needs no listeners of its own.
function installConcepts() {
  const termIn = (event) => (event.target instanceof Element ? event.target.closest('[data-concept]') : null);
  document.addEventListener('pointerover', (event) => {
    if (event.pointerType === 'touch') return; // a tap is a click; let that path decide
    const owner = termIn(event);
    if (owner) showTip(owner);
  });
  document.addEventListener('pointerout', (event) => {
    if (event.pointerType === 'touch') return;
    if (termIn(event) === tipOwner) hideTip();
  });
  document.addEventListener('focusin', (event) => {
    const owner = termIn(event);
    if (owner) showTip(owner);
    else hideTip();
  });
  document.addEventListener('focusout', (event) => {
    if (termIn(event) === tipOwner) hideTip();
  });
  // A tap, or Enter on a focused term. Both land here, so touch and keyboard share one path.
  document.addEventListener('click', (event) => {
    const owner = termIn(event);
    if (owner) showTip(owner);
    else hideTip();
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') hideTip();
    if ((event.key === 'Enter' || event.key === ' ') && termIn(event)) {
      event.preventDefault();
      showTip(termIn(event));
    }
  });
  window.addEventListener('scroll', hideTip, true);
  window.addEventListener('resize', hideTip);
}

// Installed at import rather than from startRouter, so a term is live wherever the helpers are used.
// The listeners are delegated and cheap, and the popover element itself is built lazily.
installConcepts();

// A heading may be a node, because the worst jargon on a screen is usually a column name. The
// phone reflow reads a cell's column back off this string, so a node's text is what gets used.
function headerLabel(header) {
  return header instanceof Node ? header.textContent : String(header);
}

// A table that survives a phone. Each cell carries its column name so the stylesheet can reflow the
// row into a labelled card below the breakpoint, which is how a wide operator table stays readable.
export function table(headers, rows) {
  const body = h(
    'tbody',
    {},
    rows.length ? rows : h('tr', {}, h('td', { colspan: headers.length, class: 'empty' }, 'Nothing to show')),
  );
  for (const row of body.querySelectorAll('tr')) {
    [...row.children].forEach((cell, index) => {
      if (headers[index] !== undefined) cell.setAttribute('data-label', headerLabel(headers[index]));
    });
  }
  // A column whose every cell is a figure gets a right-aligned heading, so the heading sits over the digits.
  const bodyRows = [...body.querySelectorAll('tr')];
  const numeric = headers.map((_, index) => rows.length > 0 && bodyRows.every((row) => row.children[index]?.classList.contains('num')));
  return h(
    'div',
    { class: 'table-wrapper responsive-table' },
    h('table', {}, h('thead', {}, h('tr', {}, headers.map((label, index) => h('th', { scope: 'col', class: numeric[index] ? 'num' : null }, label || 'Actions')))), body),
  );
}

const BADGE_TONES = {
  good: 'success',
  bad: 'critical',
  warn: 'warning',
  '': 'neutral',
  success: 'success',
  critical: 'critical',
  warning: 'warning',
  neutral: 'neutral',
};

const HUMAN_TERMS = {
  // Workflow States
  ERP_RECORDED: 'Paid and booked',
  ERP_PENDING: 'Paid, not booked yet',
  NEEDS_RECONCILIATION: 'Unclear',
  RECEIVED: 'New',
  ESCALATED: 'Needs review',
  ELIGIBLE: 'Ready to pay',
  AUTHORIZED: 'Authorized',
  SUBMITTED: 'Sent',
  CONFIRMED: 'Paid',
  FAILED: 'Failed',
  HELD: 'On hold',
  WAITING: 'Not due yet',
  EVIDENCE_CHECKING: 'Checking',

  // Actions & Decisions
  PAY_NOW: 'Ready to pay',
  WAIT: 'Not due yet',
  HOLD: 'On hold',
  ESCALATE: 'Needs review',
  RECONCILE: 'Payment unclear',
  REJECT: 'Rejected',

  // Events
  INVOICE_RECEIVED: 'Invoice received',
  EVIDENCE_CHECKING_STARTED: 'Checks started',
  DECISION_RECORDED: 'Checks finished',
  PAYMENT_AUTHORIZED: 'Payment authorized',
  PAYMENT_SUBMITTED: 'Payment sent',
  PAYMENT_OPERATION_SUBMITTED: 'Transaction sent',
  PAYMENT_CONFIRMED: 'Payment confirmed',
  ERP_WRITEBACK_CLAIMED: 'Booking started',
  ERP_WRITEBACK_RECORDED: 'Booked',
  ERP_BOOKED_BY_HAND: 'Booked by hand',
  FAILED_PAYMENT_FEE_BOOKED: 'Fee of the failed payment booked',
  FAILED_PAYMENT_FEE_NOT_BOOKED: 'Fee of the failed payment not booked yet',
  EVALUATED: 'Checked',

  // Case history
  case_opened: 'Problem found',
  alert_sent: 'Alert sent',
  alert_failed: 'Alert not delivered',
  source_changed: 'Accounting record changed',
  screening_match_blocks: 'Match on a sanctions or risk list, do not pay',
  recheck_still_failing: 'Checked again, still failing',
  recheck_cleared: 'Checked again, all passed',

  // Policy Checks
  supplier_record: 'Supplier',
  wallet_unverified: 'Supplier wallet',
  payee_mismatch: 'Wallet on the invoice',
  invoice_payable: 'Status of the bill',
  duplicate_invoice: 'Duplicate bill',
  invoice_line_total: 'Sum of the lines',
  accounting_invoice_match: 'Bill in accounting',
  purchase_order_match: 'Purchase order',
  missing_purchase_order: 'Purchase order',
  receipt_match: 'Goods receipt',
  missing_receipt: 'Goods receipt',
  settlement_currency: 'Currency',
  amount_limit: 'Automatic limit',
  supplier_week_limit: 'Limit per supplier and week',
  day_limit: 'Limit per day',
  cash_reserve: 'Reserve',
  treasury_fresh: 'Balance',
  address_screening: 'Supplier screening',
  early_discount: 'Early payment discount',
  payment_timing: 'Due date',
  duplicate_number_same_supplier: 'Same invoice number, same supplier',
  supplier_record_changed: 'Changes to the supplier record',
  supplier_wallet_changed: 'Change of supplier wallet',
  amount_outlier: 'Usual amount',
  duplicate_number_other_supplier: 'Same invoice number, other supplier',
  similar_amount_recent: 'Similar recent invoice',
  history_insufficient: 'Usual amount',

  // Attention & Issues
  invoice_escalated: 'Needs review',
  invoice_held: 'Invoice on hold',
  invoice_needs_reconciliation: 'Unclear result',
  invoice_failed: 'Payment failed',
  audit_chain_broken: 'Problem in the history',
  treasury_unreadable: 'Balance could not be read',
  payments_stopped: 'Payments are stopped',
  unknown_payments: 'Payments this app does not know',
  range_truncated: 'Not everything read yet',
  backup_overdue: 'No recent backup',
  wallet_gas_low: 'Little money left for gas',
  wrong_contract: 'Wrong payment contract',
  guard_paused: 'Payment contract is paused',
  above_contract_limit: 'Above the payment contract\'s limits',
  contract_budget_used: 'More than the payment contract still allows in this period',
  pending_settlement: 'An earlier payment is still open',
  replan_limit_reached: 'Too much changed during this run',
  // Why the automation made a new pay plan. The codes are in worker.py.
  candidate_no_longer_payable: 'The invoice can no longer be paid',
  no_payable_candidates: 'No invoice to pay',
  action_budget_exhausted: 'The rest waits for the next run',
  planning_inputs_changed: 'Something changed during planning',
  prepayment_evidence_changed: 'Something changed just before paying',
  replan_before_next_payment: 'A new plan is made after every payment',
  execution_or_recording_failed: 'Paying or saving went wrong',
  screenings_due: 'Supplier screening due',
  worker_failing: 'Automation is failing',
  reserve_breached: 'Balance below the reserve',
  worker_never_ran: 'Automation has not started',
  settlements_unconfirmed: 'Payments without confirmation',
  payments_not_in_ledger: 'Paid, not booked yet',
  payments_to_book_by_hand: 'Paid, to book by hand',
  exception_case: 'Invoice on hold',

  // Settlement outcomes
  settled_and_recorded: 'Paid and booked',
  settled_not_recorded: 'Paid, not booked yet',
  unconfirmed: 'Unconfirmed',
  not_attempted: 'Not paid',
  in_flight: 'Sent, waiting',

  // Worker steps
  reconcile: 'Check open payments',
  writeback: 'Book payments',
  intake: 'Import invoices',
  autopay: 'Pay invoices',
  cases: 'Recheck invoices on hold',
  rescreen: 'Screen suppliers',
  observe: 'Read the balance',

  // Ordering reasons
  configured_critical_supplier: 'Critical supplier',
  expiring_discount: 'Expiring discount',
  lateness: 'Overdue',
  imminent_due_date: 'Due soon',
  smaller_obligation: 'Smaller invoice',
  below_reserve: 'Would go below the reserve',
};

export function formatTimestamp(isoString) {
  if (!isoString || typeof isoString !== 'string') return isoString || '—';
  try {
    const d = new Date(isoString);
    if (isNaN(d.getTime())) return isoString;
    return d.toISOString().replace('T', ' ').slice(0, 19);
  } catch {
    return isoString;
  }
}

// The same state covers a payment that may have gone out and checks that could not run. Only the first
// one has a payment, so a place that knows the payment says which it is.
export function stateLabel(state, payment) {
  if (state !== 'NEEDS_RECONCILIATION') return state;
  return payment && payment.state !== 'FAILED' ? 'Payment unclear' : 'Checks did not run';
}

export function badge(text, kind = '') {
  const content = typeof text === 'string' ? humanizeCode(text) : text;
  return h('span', { class: `badge ${BADGE_TONES[kind] || 'neutral'}` }, content);
}

// State to a colour tone, so a reviewer can read a workflow state at a glance. The badge always
// carries the state text as well, so the colour is reinforcement rather than the only signal.
// One labelled figure at a time, arranged by the caller in a `.stats` grid. Money is the hero:
// the value is the largest type on the page, the unit sits beside it, and the tone is reinforcement.
export function statGrid(items) {
  return h(
    'div',
    { class: 'stats' },
    items.map(({ label, value, unit, tone, concept: term, note, icon: glyph }) =>
      h(
        'div',
        { class: `stat${tone === 'bad' ? ' bad' : tone === 'warn' ? ' warn' : tone === 'good' ? ' ok' : ''}` },
        h(
          'div',
          { class: 'stat-head' },
          h('div', { class: 'label' }, term ? concept(term, label) : label),
          glyph ? h('span', { class: 'stat-icon' }, icon(glyph)) : null,
        ),
        h('div', { class: 'value' }, unit === 'USDC' ? formatAmount(value) : `${value ?? '—'}`, unit ? h('span', { class: 'unit' }, ` ${unit}`) : null),
        note ? h('div', { class: 'note' }, note) : null,
      ),
    ),
  );
}

/**
 * The page heading: the title, and how many rows are behind it.
 *
 * Every view opens with one, so a reader always knows which screen they are on and what it is
 * counting. The mock this console follows made the same move, and it is the cheapest way to stop a
 * long table looking like it starts in the middle of nowhere. When the title only repeats the page
 * header, the row keeps the count and the actions and drops the heading.
 */
export function sectionHeading({ title, trailing = null }) {
  const side =
    !trailing
      ? null
      : h(
          'div',
          { class: 'section-heading-side' },
          trailing,
        );
  // The header already names the page. Printing the same words again as a second heading gives a
  // screen reader two stops for one idea, so a repeat becomes a plain row of count and actions.
  if (title === document.getElementById('page-title')?.textContent) {
    return side ? h('div', { class: 'section-heading section-toolbar' }, side) : document.createDocumentFragment();
  }
  return h(
    'div',
    { class: 'section-heading' },
    h(
      'div',
      { class: 'section-heading-copy' },
      h('h2', { class: 'section-title' }, title),
    ),
    side,
  );
}

// The icon set, inline. No sprite sheet and no downloaded pack: the console may not load an
// external asset, and seven small paths cost less than the rule that would have to break.
const ICONS = {
  layout: ['rect|3|3|18|18|2', 'line|3|9|21|9', 'line|9|21|9|9'],
  alert: ['path|M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z', 'line|12|9|12|13', 'line|12|17|12.01|17'],
  activity: ['polyline|22 12 18 12 15 21 9 3 6 12 2 12'],
  settings: ['circle|12|12|3', 'path|M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z'],
  wallet: ['path|M21 12V7H5a2 2 0 0 1 0-4h14v4', 'path|M3 5v14a2 2 0 0 0 2 2h16v-5', 'path|M18 12a2 2 0 0 0 0 4h4v-4Z'],
  shield: ['path|M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z'],
  fileText: ['path|M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z', 'polyline|14 2 14 8 20 8', 'line|16|13|8|13', 'line|16|17|8|17'],
  list: ['line|8|6|21|6', 'line|8|12|21|12', 'line|8|18|21|18', 'line|3|6|3.01|6', 'line|3|12|3.01|12', 'line|3|18|3.01|18'],
  cpu: ['rect|4|4|16|16|2', 'rect|9|9|6|6', 'line|9|1|9|4', 'line|15|1|15|4', 'line|9|20|9|23', 'line|15|20|15|23', 'line|20|9|23|9', 'line|20|14|23|14', 'line|1|9|4|9', 'line|1|14|4|14'],
  check: ['polyline|20 6 9 17 4 12'],
};

/** One inline SVG. Unknown names fall back to the grid icon rather than rendering nothing. */
export function icon(name, size = 18) {
  const parts = ICONS[name] || ICONS.layout;
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  for (const [key, value] of Object.entries({ width: size, height: size, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', 'stroke-width': '2', 'stroke-linecap': 'round', 'stroke-linejoin': 'round' })) {
    svg.setAttribute(key, value);
  }
  for (const part of parts) {
    const [tag, ...rest] = part.split('|');
    const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
    if (tag === 'polyline') {
      node.setAttribute('points', rest[0]);
    } else if (tag === 'path') {
      node.setAttribute('d', rest[0]);
    } else {
      const names = { rect: ['x', 'y', 'width', 'height', 'rx'], circle: ['cx', 'cy', 'r'], line: ['x1', 'y1', 'x2', 'y2'] }[tag] || [];
      rest.forEach((value, index) => names[index] && node.setAttribute(names[index], value));
    }
    svg.append(node);
  }
  return svg;
}

export function stateTone(state) {
  if (!state) return '';
  if (['ELIGIBLE', 'CONFIRMED', 'ERP_RECORDED'].includes(state)) return 'good';
  if (['ESCALATED', 'HELD', 'NEEDS_RECONCILIATION', 'FAILED'].includes(state)) return 'bad';
  if (['WAITING', 'AUTHORIZED', 'SUBMITTED', 'ERP_PENDING'].includes(state)) return 'warn';
  return '';
}

export function panel(title, ...content) {
  return h('section', { class: 'card' }, h('h2', {}, title), ...content);
}

// A panel that starts closed. For detail a reader reaches for occasionally, so the screen leads with
// what needs doing.
export function collapsible(title, ...content) {
  return h('details', { class: 'card' }, h('summary', {}, h('h2', {}, title)), ...content);
}

export function errorPanel(error) {
  return h('div', { class: 'error', role: 'alert' }, h('strong', {}, 'Request failed'), h('div', {}, String(error.message || error)));
}

// One short line of plain language for anything the system says. Fetched once from the server's
// own words so the console cannot drift from the backend, and silent when it has not loaded yet
// rather than guessing. Exported under _test so the console suite can assert what is here.
let explanations = {};

const explanationsReady = fetch('/explanations.json')
  .then((response) => (response.ok ? response.json() : {}))
  .then((loaded) => {
    explanations = loaded || {};
    drawTip();
  })
  .catch(() => {});

export function explain(kind, code, simulated = false) {
  const entry = (explanations && explanations[kind] && explanations[kind][code]) || null;
  if (!entry || !entry.plain) return '';
  return simulated && entry.simulated ? `${entry.plain} ${entry.simulated}` : entry.plain;
}

export function explainAction(kind, code) {
  const entry = (explanations && explanations[kind] && explanations[kind][code]) || null;
  return entry && entry.action ? entry.action : '';
}

// The service's plain words for one code, shown always rather than only while the explanations are
// on. Reading a screen should not require decoding NEEDS_RECONCILIATION first, whether or not the
// reader is new here, so this is part of the console rather than part of the guided layer.
export function plainWords(kind, code, simulated = false) {
  const text = explain(kind, code, simulated);
  return text ? h('div', { class: 'muted' }, text) : null;
}

// The backend's suggested next move for one code, shown only while the reader is being walked
// through. It is additive by design: a summary already says what happened, so this line only ever
// adds what to do about it, and it disappears entirely once the reader knows the vocabulary.
export function nextStep(kind, code) {
  if (!guided()) return null;
  const action = explainAction(kind, code);
  if (!action) return null;
  return h('p', { class: 'guide-note' }, h('span', { class: 'guide-note-label' }, 'What to do: '), action);
}

export function humanizeCode(code) {
  if (!code || typeof code !== 'string') return '';
  if (HUMAN_TERMS[code]) return HUMAN_TERMS[code];
  const upper = code.toUpperCase();
  if (HUMAN_TERMS[upper]) return HUMAN_TERMS[upper];
  const lower = code.toLowerCase();
  if (HUMAN_TERMS[lower]) return HUMAN_TERMS[lower];
  const words = code.replace(/[_-]+/g, ' ').trim();
  const isCode = /[_-]/.test(code) || !/\s/.test(code);
  return words.charAt(0).toUpperCase() + (isCode ? words.slice(1).toLowerCase() : words.slice(1));
}

// What became of a saved pay plan, for the pages that list them.
const PLAN_RESULTS = {
  recorded: ['Result unknown', 'warn'], executed: ['Tried to pay', ''],
  invalidated: ['Planned again', 'warn'], deferred: ['Postponed', 'warn'],
  failed: ['Stopped by an error', 'bad'], empty: ['Nothing to pay', ''],
};

export function planResult(status, reason) {
  const [label, tone] = PLAN_RESULTS[status] || [humanizeCode(status) || 'Result unknown', ''];
  // These two always come with the same reason, and it adds nothing to the label.
  const why = ['executed', 'empty'].includes(status) ? '' : humanizeCode(reason);
  return { label, tone, why };
}

/** Who put the invoices in order. */
export function orderedBy(name) {
  return { heuristics: 'Fixed rules', planner: 'Language model' }[name] || humanizeCode(name);
}

const views = new Map();

// What the header calls each view. The nav labels the same destinations; these are the page titles,
// which say what the screen is rather than what it is called in the sidebar.
const TITLES = {
  overview: 'Overview',
  attention: 'Needs attention',
  queue: 'Invoices',
  payments: 'Payments',
  audit: 'History',
  worker: 'Automation',
  treasury: 'Cash and suppliers',
  setup: 'Setup',
  invoice: 'Invoice',
};

export function registerView(name, render) {
  views.set(name, render);
}

// A completed pass is evidence of past work, not evidence that a loop is running now.
// The hosted demo runs it once, on purpose, so an old run is no warning there.
export function workerHealth(status, now = Date.now(), { runsOnce = false } = {}) {
  if (!status) return { label: 'Status unavailable', tone: 'warn' };
  if (!status.last) return { label: 'Has not run yet', tone: 'warn' };
  const last = status.last;
  const finished = Date.parse(last.finished_at);
  if (!Number.isFinite(finished)) return { label: 'Last run unknown', tone: 'warn' };
  const age = Math.max(0, Math.floor((now - finished) / 60000));
  const failed = status.consecutive_failures > 0 || last.outcome !== 'ok';
  return { label: `${failed ? 'Last run had a problem' : 'Last run'} · ${age < 1 ? 'just now' : `${age}m ago`}`, tone: failed ? 'bad' : age >= 5 && !runsOnce ? 'warn' : 'ok' };
}

export function deploymentLabel(deployment) {
  if (!deployment) return 'Environment unknown';
  if (deployment.hosted && deployment.mode === 'demo') return 'Demo · no real money';
  if (deployment.mode === 'demo') return 'Demo · no real money';
  if (deployment.payment_provider === 'mock' && deployment.accounting_provider === 'frappe') return 'ERPNext connected · payments simulated';
  if (deployment.network === 'mainnet' && deployment.payment_provider !== 'mock') return 'Arc mainnet · real money';
  if (deployment.mode === 'mixed') return 'Partly simulated · see Setup';
  if (deployment.mode === 'testnet') return 'Arc Testnet · test money';
  return 'Environment unknown';
}

export async function deploymentContext() {
  const setup = await api('/setup');
  const deployment = setup.deployment;
  // Any installed accounting connector may be named; only an empty or missing one is unknown.
  if (!deployment || !['mock', 'circle', 'local'].includes(deployment.payment_provider)
      || typeof deployment.accounting_provider !== 'string' || !deployment.accounting_provider.trim()) {
    throw new ApiError(0, { code: 'environment_unknown', message: 'Could not tell whether payments are real or simulated. Check Setup first.' });
  }
  return deployment;
}

// Which ledger a payment will be written to, named as the operator configured it.
export function ledgerLabel(deployment) {
  if (deployment.accounting_provider === 'mock') return 'Simulated';
  if (deployment.accounting_provider === 'frappe') return 'Booked in ERPNext';
  return `Booked in ${deployment.accounting_provider}`;
}

// The payment dialog's words. Mainnet is named in all three, because that payment cannot be undone.
export function paymentDialogText(deployment) {
  if (deployment.payment_provider === 'mock') {
    return { title: 'Confirm simulated payment', warning: 'This is a demo. No money moves.', button: 'Pay (simulated)' };
  }
  if (deployment.network === 'mainnet') {
    return { title: 'Confirm mainnet payment', warning: 'This sends real USDC on Arc mainnet and cannot be undone.', button: 'Send mainnet payment' };
  }
  return { title: 'Confirm testnet payment', warning: 'This sends test USDC on Arc Testnet.', button: 'Send testnet payment' };
}

// Native modal: amount and recipient are read-only, and opening it never submits anything.
export function confirmPayment(invoice, supplier, deployment) {
  return new Promise((resolve) => {
    const text = paymentDialogText(deployment);
    const dialog = h('dialog', { class: 'payment-dialog', 'aria-labelledby': 'payment-confirm-title' });
    const finish = (accepted) => { dialog.close(); dialog.remove(); resolve(accepted); };
    dialog.append(
      h('h2', { id: 'payment-confirm-title' }, text.title),
      h('p', { class: 'muted' }, text.warning),
      h('dl', { class: 'facts' },
        h('dt', {}, 'Invoice'), h('dd', {}, invoice.invoice_number),
        h('dt', {}, 'Amount'), h('dd', {}, money(invoice.amount, invoice.currency)),
        h('dt', {}, 'Supplier wallet'), h('dd', { class: 'mono' }, supplier.wallet),
        h('dt', {}, 'Accounting'), h('dd', {}, ledgerLabel(deployment)),
      ),
      h('p', { class: 'guide-note' }, 'All checks run once more before the payment is sent.'),
      h('div', { class: 'action-row' },
        h('button', { type: 'button', autofocus: true, 'data-action': 'cancel-payment', onclick: () => finish(false) }, 'Cancel'),
        h('button', { type: 'button', class: 'btn-primary', 'data-action': 'confirm-payment', onclick: () => finish(true) }, text.button),
      ),
    );
    dialog.addEventListener('cancel', (event) => { event.preventDefault(); finish(false); });
    document.body.append(dialog);
    dialog.showModal();
  });
}

// One action at a time with feedback kept next to the control, not in a blocking browser alert.
export function actionButton(label, run, feedback, attrs = {}) {
  return h('button', {
    type: 'button', ...attrs,
    onclick: async (event) => {
      const button = event.currentTarget;
      const hadFocus = document.activeElement === button;
      button.disabled = true;
      button.textContent = 'Working…';
      feedback.replaceChildren();
      try { await run(); }
      catch (error) { feedback.replaceChildren(errorPanel(error)); }
      finally {
        button.disabled = false;
        button.textContent = label;
        // Disabling a focused action clears focus before a modal can remember its opener.
        // Restore only if the action survived and navigation/another control did not take focus.
        if (hadFocus && button.isConnected && document.activeElement === document.body) button.focus();
      }
    },
  }, label);
}

let shellGeneration = 0;
export async function refreshShell() {
  const generation = ++shellGeneration;
  const results = await Promise.allSettled([api('/attention'), api('/forecast?days=30'), api('/worker/status'), api('/setup')]);
  if (generation !== shellGeneration) return;
  const value = (index) => results[index].status === 'fulfilled' ? results[index].value : null;
  const attention = value(0), forecast = value(1), worker = value(2), setup = value(3);
  const dot = document.getElementById('agent-dot'), text = document.getElementById('agent-text');
  const pill = document.getElementById('balance-pill'), count = document.getElementById('attention-count');
  const environment = document.getElementById('environment-label');
  const health = workerHealth(worker, Date.now(), { runsOnce: Boolean(setup?.deployment?.hosted) });
  if (dot) dot.className = `agent-dot ${health.tone}`;
  if (text) text.textContent = health.label;
  if (pill) pill.textContent = forecast && forecast.balance_usdc != null ? money(forecast.balance_usdc) : 'Balance unavailable';
  if (count) {
    const problems = attention ? (attention.critical || 0) + (attention.warning || 0) : 0;
    count.hidden = !problems;
    count.textContent = String(problems);
  }
  if (environment) {
    environment.textContent = deploymentLabel(setup && setup.deployment);
    const mode = setup?.deployment?.mode;
    environment.dataset.tone = mode === 'demo' || mode === 'testnet' ? 'test' : '';
  }
}

let routeGeneration = 0;
async function route() {
  const generation = ++routeGeneration;
  const hash = window.location.hash.replace(/^#\/?/, '') || 'overview';
  const [name, ...rest] = hash.split('/');
  const render = views.get(name) || views.get('overview');
  const root = document.getElementById('view');
  const status = document.getElementById('status');
  const title = document.getElementById('page-title');
  if (title) title.textContent = TITLES[name] || TITLES.overview;
  document.title = `${TITLES[name] || TITLES.overview} · Arc Payables`;
  hideTip(); // the term a reader was pointing at is about to be replaced
  root.replaceChildren(h('p', { class: 'muted' }, 'Loading…'));
  status.replaceChildren(
    apiKey() ? h('span', { class: 'muted' }, 'API key set') : '',
  );
  for (const link of document.querySelectorAll('nav a')) {
    const active = link.getAttribute('href') === `#/${name === 'invoice' ? 'queue' : name}`;
    link.classList.toggle('active', active);
    if (active) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  const navigationWasOpen = document.getElementById('navigation')?.hasAttribute('data-open');
  document.getElementById('navigation')?.removeAttribute('data-open');
  document.getElementById('menu-toggle')?.setAttribute('aria-expanded', 'false');
  root.setAttribute('aria-busy', 'true');
  try {
    await explanationsReady;
    const page = h('div');
    await render(page, rest);
    if (generation === routeGeneration) {
      root.replaceChildren(...page.childNodes);
      if (navigationWasOpen) root.focus();
    }
  } catch (error) {
    if (generation === routeGeneration) root.replaceChildren(errorPanel(error));
  } finally {
    if (generation === routeGeneration) root.setAttribute('aria-busy', 'false');
  }
}

/** Re-render the current view through the router, and the shell facts around it. */
export function refresh() {
  refreshShell();
  return route();
}

export function startRouter() {
  window.addEventListener('hashchange', () => { refreshShell(); route(); });
  refreshShell();
  route();
  // Refresh health without re-rendering forms or discarding an operator's unsaved review.
  setInterval(() => { if (!document.hidden) refreshShell(); }, 30000);
}
