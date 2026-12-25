# Running unattended

The worker is what makes the rest of this operate without somebody pressing a button.

```bash
uv run arc-payables-worker --once                  # one pass, for a cron or a smoke test
uv run arc-payables-worker --interval 30           # passes every 30 seconds until interrupted
uv run arc-payables-worker --interval 30 --autopay  # also pay what the policy already authorized
```

A pass runs the enabled steps and stops:

| Step | What it does |
| --- | --- |
| `reconcile` | Finds settlements whose confirmation never arrived, or could not be read at the time, and asks the chain again. Repairs a record, and never rebroadcasts a payment that already left. Idempotent by design. |
| `writeback` | Finishes confirmed payments the accounting system has not taken yet, including the case where the payment entry landed and the fee entry did not. A network fee the provider could not name at settlement is asked for again rather than written off, and a failure to name it is a deferral with a backoff, never a permanent disable. It also books the fee of a payment that failed on the blockchain. |
| `intake` | Reads the payables the ledger still owes, imports the ones nobody has captured, and evaluates each against the policy. It also re-evaluates a payable it parked until a due date once that date enters the payment window, so an invoice that arrived early becomes payable on its own. Discovery is what makes the queue current without a person. |
| `rescreen` | Re-screens counterparties past their cadence and moves their risk tier. |
| `autopay` | Records a validated plan of invoices already `ELIGIBLE`/`PAY_NOW`, executes the first choice through fresh evaluation and normal authorization, then replans on the changed treasury. Off unless asked for. |
| `cases` | Re-reads the accounting evidence for each open exception case. When it changed, the invoice is evaluated again and the result goes into the case history. It also evaluates unpaid invoices again after `SCREENING_POSITIVE_MATCH_POLICY` was changed to `block`, if a reviewer could accept, or had accepted, their sanctions match. It leaves an invoice a reviewer rejected alone until a reviewer reopens or approves it. It records, alerts once and re-evaluates; it never approves, waives or edits a record. |
| `observe` | Reports the balance, the reserve headroom and the guard's budgets. Observation is not evidence, so this writes nothing. |
| `compare` | Reads the payment contract's events on from the last saved block and counts payments this app has no record of. Skipped with mock payments. |

`bash script/unattended-loop-demo.sh` runs one such pass against mock providers in a temporary directory and prints a short summary. It refuses to start if a live provider variable is set.

Run against a live ledger with autopay on, the whole chain runs in one pass: the pass above found
three payables nobody had imported, evaluated all three, and paid none of them, because screening has
no provider configured and the policy therefore requires a person. That refusal is the point. Nothing
in the pass can turn an escalation into a payment, and a payable it will not settle, such as an
invoice in a currency the system has no rate for, is recorded as declined with the reason rather than
counted as a failure.

**What it cannot do.** It never approves anything: an escalated invoice still needs a person, and the
worker has no approval path at all. It runs the same workflow the API serves, so a payment it starts
produces the same evidence hash, the same permit and the same audit chain as one a person starts. The
guard's caps bind it exactly as they bind anything else, and `--autopay` only pays invoices the
deterministic policy already put in `ELIGIBLE` with a `PAY_NOW` decision. Autopay is off unless asked
for, because deciding to spend unattended is a policy an operator should state rather than inherit.
Discovery is a separate switch (`--no-intake`) and is on by default, because reading what a ledger
owes and deciding it is not the same act as spending it.

**What it is built to survive.** One broken invoice does not stop the rest of the queue, one broken
step does not stop the pass, and a failed pass does not stop the loop. Every pass is recorded, so a
worker running as its own process is still visible to the API. `--max-actions` caps the work in a
single pass, and what it defers is picked up by the next one rather than lost.

## Supervised service

The single-host Podman Compose deployment runs one API and one worker against a shared SQLite volume. It defines restart policies, healthchecks, and a host-local Prometheus scrape example. See the [deployment runbook](../deploy/arc-payables/README.md) for configuration, startup, health, alerts, and storage limits. The console's Worker view reads `GET /worker/status`.

## Metrics

`GET /metrics` exposes the Prometheus text format. It needs the API key, and it also accepts it as a
bearer token, because Prometheus cannot send `X-API-Key`:

```yaml
scrape_configs:
  - job_name: arc-payables
    authorization:
      credentials: <API_KEY>
    static_configs:
      - targets: ["127.0.0.1:8000"]
```

The metrics worth alerting on:

| Metric | Why |
| --- | --- |
| `arc_payables_worker_consecutive_failures` | A single degraded pass is noise; a run of them means the loop is not doing its job. |
| `arc_payables_worker_last_run_timestamp_seconds` | A worker that stopped is worse than no worker, because the operator believes it is running. |
| `arc_payables_payments_needing_attention{reason="unconfirmed"}` | Settlements nobody has confirmed. |
| `arc_payables_payments_needing_attention{reason="unrecorded"}` | Money that left but is not in the ledger. |
| `arc_payables_audit_chain_ok` | Zero means the audit chain no longer verifies, which outranks everything else here. |
| `arc_payables_reserve_headroom_usdc` | Negative means the reserve floor is already breached. |
| `arc_payables_unknown_payments` | The contract paid something this app has no record of. |
| `arc_payables_wallet_gas_usdc` | What the paying wallet has left for gas. With a local key, `wallet_gas_low` is raised below 0.1 USDC. With Circle it is only a note, because Circle can pay the gas. |
| `arc_payables_backup_overdue` | The newest good backup is too old, or there is none. |
| `arc_payables_payments_stopped` | Someone stopped all payments in this app. |
| `arc_payables_guard_paused` | The payment contract itself is paused, so nothing can settle. |

Labels are deliberately bounded. States, statuses, kinds and outcomes are small vocabularies;
supplier names and invoice ids are not, and a label whose value grows with the data is how a metrics
endpoint becomes a memory leak.
