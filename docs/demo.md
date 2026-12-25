# Run the demo locally

## What runs without credentials

A reviewer can run the whole workflow with no accounts, no keys and no network access. The defaults
are `PAYMENT_PROVIDER=mock`, `ACCOUNTING_PROVIDER=mock` and `SCREENING_PROVIDER=fixture`, and the
payment guard's own compiled bytecode is exercised on a local EVM and in the Foundry suite.

| Command | What it demonstrates | Credentials |
| --- | --- | --- |
| `forge build && uv run pytest -q` | The full Python suite. The executor tests drive the compiled guard, so run `forge build` first (it needs Foundry's `forge` and `anvil` on PATH) | none |
| `forge build && forge test` | The guard's unit tests and invariants | none |
| `uv run arc-payables-fake-circle` | The real `PaymentVault` bytecode on a local chain carrying Arc's chain id, behind an emulated Circle W3S API | none |
| `uv run pytest tests/test_circle_executor.py -q -k budget` | The contract refusing a payment the policy approved | none |
| seed, then the API or `/console` | Evaluate, decide, pay, write back and verify the audit chain | none |

Run against a fresh database with default settings, the seeded legitimate invoice reaches
`ELIGIBLE`/`PAY_NOW` with no failing checks and settles to `ERP_RECORDED`, the suspicious invoice
escalates on seven checks, and the audit chain verifies. Only the chain and the ledger are
simulated on that path, and every response says so.

The console is the fastest way in. With the default mock providers, one command and no key:

```bash
uv run uvicorn arc_payables.api:app      # API and console on 127.0.0.1:8000
# open http://127.0.0.1:8000/console/ and choose Load example invoices
```

Overview guides you through loading examples, evaluating the clean and blocked invoices, explicitly
confirming a simulated payment, inspecting its ledger entries and verifying the signed history.
Opening a page never evaluates or pays an invoice. `POST /demo/start` works only with mock accounting
and payments, fixture screening and no external planner; it preserves existing invoices and refuses
to overwrite pre-existing accounting fixtures. It never changes configuration or submits funds.
`uv run arc-payables-seed` remains available for the command-line demo.

Straight after seeding the console is thin: two invoices still waiting to be looked at, an empty
settlement log, and a worker that has never run. One more command fills every screen, and it is what
the smoke script does before it renders anything:

```bash
uv run arc-payables-worker --once --autopay --intake
```

That one pass captures a payable, evaluates it against the policy, pays it through the mock
provider, writes it back to the ledger, and records the six steps it took. Nothing leaves the
machine: the demo adapters are selected unless a provider is explicitly configured.

With nothing configured, `/console/`, `/invoices`, `/plan`, `/forecast`, `/suppliers`,
`/worker/status` and `/audit/verify` all answer without a credential. That is deliberate rather than
sloppy: the demo providers hold nothing worth protecting, and the API refuses to start an external
integration at all until a key is configured, so the open path is only ever the local demo. The
console asks for a key so that the same page works against a configured deployment.

Live components need the operator's own credentials, and none are in this repository:

| Component | Needs | Without it |
| --- | --- | --- |
| Arc Testnet settlement | A funded wallet, a deployed guard, the policy signing key | The mock provider settles locally |
| ERPNext writeback | A reachable site and a scoped API user | The mock connector records locally |
| Circle Developer-Controlled Wallets | API key, entity secret, SCA wallet | The credential-free executor stands in |
| OpenSanctions screening | An API key | The fixture provider answers, and a live run escalates every invoice |

Each is configuration, not code. What the live runs produced is recorded under
[Security and integration limitations](limitations.md).

## Local setup and demo

Before pilot onboarding or recording, complete the [manual readiness checklist](manual-readiness.md).
`bash script/manual-readiness-demo.sh` opens an isolated, mock-only console on port 8097 with a fresh
disposable database and no inherited credentials. It does not touch your existing app or move funds.


Requirements: Python 3.11+, `uv`, Foundry (`forge`).

```bash
uv sync
cp .env.example .env     # optional for defaults; never commit this local file
uv run arc-payables-migrate
uv run arc-payables-seed      # seeds mock records
uv run uvicorn arc_payables.api:app --reload
uv run arc-payables-verify-arc  # optional read-only check against live Arc Testnet
```

The API defaults to `PAYMENT_PROVIDER=mock` and `ACCOUNTING_PROVIDER=mock`. No credentials are needed for evaluation or tests. The local demo thresholds are **1,000 USDC maximum unattended invoice** and **2,000 USDC minimum post-payment reserve**; these are examples, not business recommendations. The mock wallet starts with 5,000 USDC. All are configurable. Mock transaction hashes and ERP entry IDs are simulations, not actual integrations or payments.

Evaluate the seeded invoices:

```bash
curl -s http://127.0.0.1:8000/health
curl -s http://127.0.0.1:8000/ready
curl -s -X POST http://127.0.0.1:8000/invoices/demo-invoice-legitimate/evaluate
curl -s -X POST http://127.0.0.1:8000/invoices/demo-invoice-suspicious/evaluate
```

The first should become `ELIGIBLE` / `PAY_NOW`; the second is stopped and escalated (`ESCALATE`) because the invoice address is untrusted and disagrees with the supplier record, and the billed PO/receipt evidence does not match. A demo payment can then exercise the mock-only path:

```bash
curl -s -X POST http://127.0.0.1:8000/invoices/demo-invoice-legitimate/payment
curl -s http://127.0.0.1:8000/invoices/demo-invoice-legitimate/events
```

Imported ERPNext invoices are the payable path. The seed includes one invoice that exists in the
simulated ERP but has not been captured locally yet:

```bash
curl -s -X POST http://127.0.0.1:8000/invoices/import \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: 6f1c3a15-6a6f-4a1b-9a1e-1d0f4a1e77aa' \
  -d '{"external_invoice_id":"PINV-ACME-2026-003"}'
```

**An invoice with no linked accounting record is not payable by this agent.** Paying an
unlinked invoice would mean trusting submitted invoice data with no independent accounting
record of the payable, so `accounting_invoice_match` fails closed and the invoice stops at
human review. An invoice is payable only when the connector produces a linked Purchase
Invoice whose amount, currency, supplier reference, and line items match the captured
data. This is why the manifest above is the intended payable route.

Create/import invoice requests require an `Idempotency-Key` UUID v4. Example capture (this
invoice is held until a matching accounting record exists):

```bash
curl -s -X POST http://127.0.0.1:8000/invoices \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: 2a7be542-94c9-4dfa-92fc-b7037f11a120' \
  -d '{
    "supplier_id":"SUP-ACME-001",
    "invoice_number":"ACME-INV-2026-100",
    "invoice_date":"2026-01-01",
    "due_date":"2026-01-20",
    "amount":"250.00",
    "currency":"USDC",
    "invoice_payee_address":"0x1111111111111111111111111111111111111111",
    "purchase_invoice_id":"PINV-100",
    "purchase_order_ids":["PO-ACME-2026-001"],
    "receipt_ids":["PR-ACME-2026-001"],
    "lines":[{"item_code":"INDUSTRIAL-FILTER","quantity":"10","amount":"250.00","purchase_order_line_id":"POL-ACME-2026-001-1","receipt_line_ids":["PRL-ACME-2026-001-1"]}],
    "untrusted_text":"Invoice note/OCR is accepted only as untrusted input and is not persisted."
  }'
```

API routes are listed in Swagger at `/docs`. Configure `API_KEY` before enabling Circle or Frappe adapters; write endpoints reject external-adapter operation without API auth. Human approval also requires a separate `APPROVAL_TOKEN`, and a reviewer may only acknowledge the listed exceptions, never choose a destination address. Do not put secrets in chat, command history, source control, logs, or model context.
