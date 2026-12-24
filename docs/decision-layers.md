# Decision layers, payment order and treasury

## Decision layers

The advisory layer is optional and selectable; the deterministic policy is always the authority.

| `DECISION_LAYER` | Behaviour |
| --- | --- |
| `policy` | No advisory opinion at all. The deterministic checks are the only view, and the audit record says so. |
| `heuristics` (default) | The fast, explainable layer: named observations about evidence gaps and trade-offs, each with a reason and a confidence. No model call. |
| `dual_process` | The fast layer first; a bounded planner is consulted only for genuine trade-offs. |

A planner also has to be configured before it can be reached: `DECISION_LAYER=dual_process` plus
`PLANNER_BASE_URL` and `PLANNER_MODEL` pointing at any OpenAI-compatible endpoint. On the fast layer
alone, or on a clean invoice, no model is called at all, and the Overview screen states which of the
two is running rather than leaving it to be assumed.

One recorded run against a live model (DeepSeek V4.1 Flash, mock providers, no funds moved) is in
[Decision layer: one live-model run](decision-layer-evidence.md). The model deliberated on a limit
trade-off, named and ignored an injected instruction, and chose a different queue order than the
rules, while the deterministic policy and the contract caps stayed in force.

The labelled evaluation set, the harness (`script/decision-eval.py`) and what runs after the model are described in [Policy after the model](policy-after-the-model.md). Its headline numbers come from a scripted fake model; the fifteen live-model runs across three models, including the inconclusive one, and the live injection runs are listed there.

**`PLANNER_BASE_URL` is a trust boundary you choose.** The prompt carries invoice and supplier
details, so point it only at an endpoint you would send those documents to, and prefer HTTPS: this
service does not require a secure scheme, so an `http://` value sends them in cleartext. The
response is treated as untrusted input, it is validated to be a reordering of the invoices already
eligible, and anything else is discarded in favour of the deterministic order, so a hostile or
injected answer can misorder the queue but cannot add, drop, resize or authorize a payment.

Two things reach it:

* **The decision**, and only for a trade-off between acceptable outcomes: an amount above the
automatic limit, pressure on the treasury reserve, or an invoice that is not due yet. A missing fact
is never sent, because a slower opinion cannot supply evidence that does not exist.
* **The queue order**, when two or more invoices are payable at once. With one payable there is
nothing to sequence, so the heuristic order stands unchallenged.

Both of those are hesitations rather than authorizations, and every case that reaches the planner
ends as an escalation or a wait. The clean invoice that pays itself is the one that never consults a
model. That is deliberate, and it means a demonstration of the deliberating layer shows a decision
awaiting a person rather than an autonomous payment.

What the planner may and may not do:

* It is asked only about trade-offs: the amount against the automatic limit, the treasury reserve, payment timing. A missing fact is never sent to it, because reasoning cannot supply evidence that does not exist.
* It may choose only from the actions the caller permits, and its reply is validated strictly. Anything malformed, slow, unavailable or off-list is rejected, and the fast layer's answer stands unchanged.
* It cannot change the destination, the amount, or whether approval is required. A planner that says `PAY_NOW` where the policy disagrees changes nothing: the disagreement is recorded and surfaces as an escalation.
* Its answers are recorded in the audit chain with model identity, prompt hash, response hash, latency and outcome, so "which layer decided, and on what basis" stays answerable long afterwards.

Captured free text (for example OCR output) reaches the planner only in an explicitly-labelled, bounded field, and the system prompt instructs the model to treat all evidence as data. An adversarial test drives a model that has "complied" with an injected instruction and asserts that nothing about the payment changes: not the destination, not the amount, not the authorization.

## Which payable to pay first

Individual evaluation answers "may this invoice be paid?". `GET /plan` answers the question a treasury actually faces: several invoices are payable, the balance covers some of them, and paying the wrong one first costs money.

The split between advice and money is deliberate:

* **Ordering is advisory.** The heuristic order is operator-configured critical suppliers first, then expiring discount, lateness, imminent due dates, and the smaller obligation. The sort key is a tuple of business facts, not weights, so each position has a readable reason. With `DECISION_LAYER=dual_process` a planner may reorder the queue.
* **Spending is deterministic.** The allocation applies the reserve floor and the balance in code, by walking the order and stopping when the next invoice would breach the reserve. A planner may reorder; it may never decide how much leaves.

So the worst a confused planner can do is sequence the same payments differently. Validation requires exactly the offered invoices, each once, each with a reason: an added, omitted, duplicated or unexplained invoice rejects the whole answer and the deterministic order stands.

`GET /plan` is read-only: it derives decisions from live evidence without recording them. Settled or already-authorized invoices are never proposed as new payments. Invoices that are not payable appear with their reason.

**Closed-loop execution.** With autopay explicitly enabled, the worker records the plan, input fingerprint, ordering rationale and model trace before attempting its first selected invoice. It checks **all competing evidence**, treasury, calendar and configuration again without another model call, re-evaluates the chosen invoice, and uses the unchanged guarded authorization path. Changed inputs invalidate the advice rather than being silently accepted. After each attempt it records the payment/confirmation/ledger outcome and builds a new plan; uncertain or pending settlements stop new spending. Replanning is bounded per pass, and intake and payment share the action cap.

Only previously policy-eligible invoices enter worker plans. Held, unreviewed and human-escalated invoices cannot be promoted by ordering. Approval remains bound to the exact evidence; changed evidence can require human review again. An atomic authorization-revision check prevents concurrent requests from funding different obligations against the same pre-payment balance. Existing settlement retries remain idempotent.

`GET /plans` returns the latest 20 recorded plans and their outcomes; the Invoices page shows this history separately from the live preview. Plans with invoices are copied into the audit chain before authorization, and outcomes are audit events too. A record marked `executed` means **an attempt**, not proof of settlement: inspect `confirmation_status` and `erp_status`. A record left `recorded` has no completion proof. After a crash the worker rebuilds advice; it never replays an old plan.

Operator business priorities may be set with `CRITICAL_SUPPLIER_IDS='["SUP-ACME-001"]'`. These tags are advisory, supplied by the operator rather than inferred from invoice prose. The optional LLM receives supplier tags, dates, discounts and the heuristic reasons; code computes affordability and protects the reserve regardless of the proposed order.

Safety/comparison checks: `uv run pytest -q tests/test_worker_planning.py`. These compare rules with mocked valid/invalid model responses under constrained liquidity, changed competing evidence, pending settlements and authorization races. They do **not** benchmark a real model's decision quality, latency or cost. No Jev integration or live-payment setting is enabled by this work.

## Treasury visibility and counterparty monitoring

`GET /forecast` answers the question a treasurer asks before either of the above: what is due, when, and where the balance stops covering it. Obligations are walked in **due-date order** against the balance, keeping the reserve intact, so the forecast and the payment plan cannot disagree about what is affordable. Two things are kept apart. An invoice whose evidence is incomplete is still money owed, so it is counted and flagged as *not payable by the agent*, with the reason. And the shortfall date is the first obligation the balance cannot cover, not the first invoice that happens to be urgent.

`arc-payables-rescreen` (or `POST /monitoring/rescreen`) re-screens every counterparty with an open invoice and keeps a **history**, so a risk-profile change is a transition rather than a silently overwritten status. A change is written to the audit chain of every open invoice it affects, which means the payment record shows when the counterparty's risk moved under it.

Screening scales authority; it never grants it:

| `SCREENING_MEDIUM_TIER_HANDLING` | Unclear screening (inconclusive / unavailable) | Flagged |
| --- | --- | --- |
| `review` (default) | a human must acknowledge it | a human must acknowledge it, and blocked by default |
| `limit` | payable unattended up to **25%** of the automatic limit | still requires a human |

On mainnet, `limit` covers inconclusive results only. When the check could not run at all, a person has to review the invoice.

`GET /suppliers` reports each counterparty's latest screening, tier, resulting automatic limit and open exposure. The tier is derived once and shared: the advisory layer and the authoritative policy read the same limit, so they cannot disagree about whether an amount is automatic.
