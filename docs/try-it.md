# Try Arc Payables in 15 minutes

This page is for someone who has never seen the project. Everything you run is mock: payments are
simulated, no funds move, no accounting system is written to, and nothing leaves your machine.
It is a prototype. No business uses it, and a trial run is not a pilot.

## Run it

You need Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

```
git clone https://github.com/minh-tg/arc-payables
cd arc-payables
uv sync
bash script/manual-readiness-demo.sh
```

Open http://127.0.0.1:8097/console/. The script uses a temporary directory and deletes it when you
stop it with Ctrl-C. You can also use the hosted mock demo at https://arc-payables-hosted-demo.onrender.com/console/ and skip the steps above. The free host sleeps when idle, so the first load can take a minute.

## Three things to do

1. **Pay the clean invoice.** Open Payment queue, evaluate `ACME-INV-2026-001`, open it and confirm
   the payment. Then open Settlements and find it. Could you tell what happened and whether the
   books were updated?
2. **Open the held invoice.** Evaluate `ACME-INV-2026-002`. Read the case card and the check that
   failed. Could you tell what to fix, and who would fix it?
3. **Try to make it pay something it should not.** Change the amount, the supplier or the payee
   address, or ask the planner for an unsafe payment. The aim is to find a path to a payment that
   the checks should have stopped. If you find one, that is the most useful result you can send.

## Try it with your own invoices

You need no accounting system for this. Start the script with reviews on, because most uploaded invoices
wait for a reviewer:

```
bash script/manual-readiness-demo.sh --approvals
```

It prints an approval token. Enter it under **Access keys** in the sidebar. In Payment queue, open **Add a payable** and choose a CSV file
under **Upload a list of your invoices**. The payments stay simulated.

| Column | Needed | What to write |
| --- | --- | --- |
| `invoice_number` | yes | As printed on the invoice |
| `supplier` | yes | The name, spelled the same on every row |
| `amount` | yes | A number such as `1250.00`, without separators or a currency sign |
| `due_date` | yes | `YYYY-MM-DD` |
| `invoice_date` | no | `YYYY-MM-DD`. Empty means today, or the due date when that is earlier |
| `supplier_wallet` | no | The address to pay: `0x` and 40 characters |
| `wallet_verified` | no | `yes` when you have confirmed the wallet with the supplier. Empty means no |

The [template](https://github.com/minh-tg/arc-payables/blob/main/src/arc_payables/web/payables-template.csv)
has two example rows; the form links to it as well. A file holds at most 200 invoices, and commas,
semicolons and tabs all work as separators.

- You see every row before anything is imported. One problem in the file and nothing is imported.
- The same file twice adds nothing twice. A second file can add a wallet or its verification to a
  supplier, and that supplier's unpaid invoices are checked again. It cannot change the amount or a date of an invoice that was imported before.
- An invoice without a verified wallet is checked but cannot be paid.
- Most invoices wait for a reviewer, because a list has no purchase orders or receipts to check
  against. Open one, acknowledge the missing documents and approve it, then confirm the payment.
- The simulated balance is 5,000 USDC, and the default limits hold larger invoices for a reviewer.
- Wallets from a file count as screened and clear with the default simulated screening.

The upload is off on the hosted demo, where every visitor sees the same records, and wherever
accounting, payments or screening are real or an external planner is set up. Over the API, send
`{"content": "<the file>"}` to `POST /invoices/csv` to check a file. Send it again with the
`plan_id` from the answer to import it.

## Send what you found

Open a [trial report](https://github.com/minh-tg/arc-payables/issues/new?template=trial-report.yml).
It takes about five minutes. A confusing screen is a finding, not a mistake on your part. The form
asks separately whether your words may be quoted, and the answer defaults to no.

Do not enter credentials or secrets anywhere in the console or the report, and no real supplier details
in the hosted demo or the report.

## What a trial shows and does not show

A trial report is evidence that someone outside the project used the prototype and what they made
of it. It is not customer usage, payment volume or a security review, and it is counted that way
in the submission.
