#!/usr/bin/env bash
# Exercise the first-payment journey against a fresh, explicitly mock-only database.
# Requires uv, chromium and agent-browser. No credentials, external integration or live payment.
set -euo pipefail
source "$(dirname "$0")/smoke-common.sh"
PORT="${PORT:-8098}"
smoke_require_free_port "$PORT"
mock_server uvicorn arc_payables.api:app --port "$PORT" >"$WORKDIR/api.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 40); do
  curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && break
  sleep 0.25
done
curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null
assert_no_payment() {
  curl -fsS "http://127.0.0.1:$PORT/payments" | python3 -c 'import json,sys; assert json.load(sys.stdin)["count"] == 0'
}
browser open "http://127.0.0.1:$PORT/console/"
ready
check "if(!document.querySelector('#environment-label').textContent.includes('Demo')) throw Error('Missing demo label');"
assert_no_payment
# M01: empty views and refresh must not invent records or run a worker.
for view in overview attention queue payments audit worker treasury setup; do
  browser open "http://127.0.0.1:$PORT/console/#/$view"
  ready
  check "if(!document.querySelector('#view').textContent.trim() || document.querySelector('#view').textContent.includes('Request failed')) throw Error('Empty view failed: $view');"
done
browser reload
ready
check "const invoices=await(await fetch('/invoices')).json(); const plans=await(await fetch('/plans')).json(); if(invoices.length || plans.plans.length) throw Error('Empty navigation created workflow records');"
assert_no_payment
browser open "http://127.0.0.1:$PORT/console/#/overview"
ready
browser click 'button[data-action=start-demo]'
browser wait --fn "document.querySelector('.journey-step')?.classList.contains('done')"
# M02: refresh keeps the two fixtures without evaluating or duplicating them.
browser reload
ready
check "const rows=await(await fetch('/invoices')).json(); if(rows.length!==2 || new Set(rows.map(r=>r.invoice.id)).size!==2 || rows.some(r=>r.decision || r.state!=='RECEIVED')) throw Error('Demo reload duplicated or evaluated invoices');"
assert_no_payment
browser open "http://127.0.0.1:$PORT/console/#/invoice/demo-invoice-suspicious"
ready
browser click 'button[data-action=evaluate]'
browser wait --text 'Fix what failed'
check "if(document.querySelector('[data-action=review-payment]') || [...document.querySelectorAll('button')].some(b=>b.textContent.includes('Accept and run checks again'))) throw Error('Blocking evidence offered approval/payment');"
check "const detail=await(await fetch('/invoices/demo-invoice-suspicious')).json(); const block=detail.decision.policy_checks.find(c=>c.code==='accounting_invoice_match'); if(detail.state!=='ESCALATED'||!block||block.passed||block.overridable) throw Error('Hard accounting block missing'); if(document.querySelector('.destination.trusted p.mono').textContent!=='0x1111111111111111111111111111111111111111'||document.querySelector('.destination input, .destination select, .destination [contenteditable]')) throw Error('Trusted destination editable or wrong');"
assert_no_payment
browser open "http://127.0.0.1:$PORT/console/#/invoice/demo-invoice-legitimate"
ready
browser click 'button[data-action=evaluate]'
browser wait 'button[data-action=review-payment]'
# Metadata failure must not create a dialog or a payment.
check "window.originalFetch=window.fetch; window.fetch=async(path,options)=>path==='/setup'?new Response('{}',{status:200}):window.originalFetch(path,options);"
browser click 'button[data-action=review-payment]'
browser wait --text 'Could not tell whether payments are real or simulated'
check "if(document.querySelector('dialog')) throw Error('Unknown mode offered confirmation'); window.fetch=window.originalFetch;"
assert_no_payment
# M06/M07/M13: keyboard review, focus visibility, Escape and the visible Cancel control.
browser focus 'button[data-action=review-payment]'
browser press Enter
browser wait 'dialog[open]'
check "const text=document.querySelector('dialog').textContent; if(!text.includes('Confirm simulated payment') || !text.includes('250.00 USDC') || !text.includes('0x1111111111111111111111111111111111111111')) throw Error('Confirmation omitted exact payment or simulation'); if(document.activeElement.dataset.action!=='cancel-payment') throw Error('Dialog did not initially focus Cancel');"
browser press Tab
check "const focus=document.activeElement; if(focus.dataset.action!=='confirm-payment' || parseFloat(getComputedStyle(focus).outlineWidth)<=0 || getComputedStyle(focus).outlineStyle==='none') throw Error('Keyboard confirmation focus missing/invisible');"
browser press Shift+Tab
check "if(document.activeElement.dataset.action!=='cancel-payment') throw Error('Reverse Tab did not return to Cancel');"
browser press Escape
browser wait --fn "!document.querySelector('dialog') && !document.querySelector('[data-action=review-payment]').disabled"
check "if(document.activeElement!==document.querySelector('[data-action=review-payment]')) throw Error('Escape cancellation did not restore review focus');"
assert_no_payment
browser press Enter
browser wait 'dialog[open]'
browser press Enter
browser wait --fn "!document.querySelector('dialog') && !document.querySelector('[data-action=review-payment]').disabled"
check "if(document.activeElement!==document.querySelector('[data-action=review-payment]')) throw Error('Cancel control did not restore review focus');"
assert_no_payment
browser press Enter
browser wait 'dialog[open]'
browser click 'button[data-action=confirm-payment]'
browser wait --text 'Paid and booked'
check "const summary=document.querySelector('.invoice-summary')?.textContent.toLowerCase(); if(!summary?.includes('the payment was simulated, so no money moved')||summary.includes('paid on chain')) throw Error('Mock result copy implies a real on-chain payment');"
curl -fsS "http://127.0.0.1:$PORT/payments" | python3 -c 'import json,sys; assert json.load(sys.stdin)["count"] == 1'
check "const detail=await(await fetch('/invoices/demo-invoice-legitimate')).json(); if(detail.state!=='ERP_RECORDED') throw Error('Ledger state not recorded');"
check "if(document.querySelector('[data-action=review-payment]')) throw Error('Duplicate payment control'); if(!document.querySelector('main').textContent.includes('Booking entry')) throw Error('Ledger entries missing');"
# M09/M15: reload and browser history cannot offer or create a second payment.
browser reload
ready
check "const payments=await(await fetch('/payments')).json(); if(payments.count!==1 || document.querySelector('[data-action=review-payment]')) throw Error('Reload offered or created duplicate payment');"
browser click '#invoice-history > summary'
browser click 'button[data-action=verify-audit]'
browser wait --text 'No changes found'
browser click 'a[href="#/payments/demo-invoice-legitimate"]'
browser wait --text 'Booking in accounting'
browser back
browser wait --fn "location.hash==='#/invoice/demo-invoice-legitimate' && document.querySelector('#view')?.getAttribute('aria-busy')==='false'"
check "if(document.querySelector('[data-action=review-payment]')) throw Error('History offered duplicate payment');"
browser forward
browser wait --fn "location.hash==='#/payments/demo-invoice-legitimate' && document.querySelector('#view')?.getAttribute('aria-busy')==='false'"
browser reload
browser wait --text 'Booking in accounting'
check "const payments=await(await fetch('/payments')).json(); if(payments.count!==1) throw Error('History/reload created duplicate payment');"
# M10: the Audit page only claims integrity after its own verification action.
browser open "http://127.0.0.1:$PORT/console/#/audit"
ready
check "if([...document.querySelectorAll('#view .badge')].some(b=>b.textContent.startsWith('No changes found'))) throw Error('Audit claimed success before verification');"
browser click '#view .credentials button'
browser wait --text 'No changes found'
check "const audit=await(await fetch('/audit/verify')).json(); if(!audit.ok || audit.signed<=0 || audit.signature_anchor!=='configured_signer') throw Error('Unanchored demo audit');"
# A delayed old route must not replace a newer one.
check "window.originalFetch=window.fetch; window.fetch=async(path,options)=>{if(String(path).startsWith('/forecast')) await new Promise(r=>setTimeout(r,500)); return window.originalFetch(path,options);}; location.hash='#/overview'; setTimeout(()=>location.hash='#/queue',20);"
browser wait --text 'Pay order ('
browser wait 700
check "if(document.querySelector('#view').textContent.includes('What you owe')) throw Error('Stale route overwrote queue'); window.fetch=window.originalFetch;"
# Populate real durable worker advice, still using only local mock providers. Opening history
# must not start payments, and expanded long evidence identifiers must fit a phone viewport.
mock_command arc-payables-worker --once --autopay --intake >/dev/null
curl -fsS "http://127.0.0.1:$PORT/plans" | python3 -c 'import json,sys; rows=json.load(sys.stdin)["plans"]; assert any(r["status"]=="executed" for r in rows)'
# Crossing API/worker process boundaries must not silently invalidate the demo audit anchor.
curl -fsS "http://127.0.0.1:$PORT/audit/verify" | python3 -c 'import json,sys; report=json.load(sys.stdin); assert report["ok"], report; assert report["signed"] > 0; assert report["signature_anchor"]=="configured_signer"'
for view in overview attention queue payments audit worker treasury setup invoice/demo-invoice-legitimate; do
  browser open "http://127.0.0.1:$PORT/console/#/$view"
  ready
  if [ "$view" = queue ]; then
    check "if(!document.querySelector('#view').textContent.toLowerCase().includes('tried to pay')) throw Error('Recorded plan history missing'); document.querySelectorAll('#view details').forEach(d=>d.open=true);"
  fi
  for width in 1440 390 320; do
    browser set viewport "$width" 900
    check "if(document.documentElement.scrollWidth > innerWidth + 1) throw Error('Horizontal overflow on $view at $width'); if(document.querySelector('#view').textContent.includes('Request failed')) throw Error('View failed: $view');"
  done
done
browser click '#menu-toggle'
check "if(document.querySelector('#menu-toggle').getAttribute('aria-expanded') !== 'true' || document.activeElement.id !== 'menu-close') throw Error('Mobile menu inaccessible');"
browser press Escape
check "if(document.querySelector('#navigation').hasAttribute('data-open') || document.activeElement.id !== 'menu-toggle') throw Error('Menu did not restore focus');"
browser set media reduced-motion
check "if(getComputedStyle(document.querySelector('.log-cursor') || document.querySelector('.agent-dot')).animationName !== 'none') throw Error('Reduced motion ignored');"
echo 'Golden path, blocked evidence, unknown mode, cancellation, route races and responsive layouts passed.'
