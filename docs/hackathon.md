# Arc Canteen Hackathon submission

Arc Payables started as an entry to the Arc Canteen Hackathon. This page keeps what was written for its judges: the criteria table, the guided tour and the evidence trail. [HISTORY.md](../HISTORY.md) records where the project started.

Each row below names one thing to look at, the command that shows it, and its state. States are defined in the legend. Nothing here claims customers or usage.

| Criterion | What to look at | Command | State |
| --- | --- | --- | --- |
| Agentic Sophistication | [Decision layers](policy-after-the-model.md): the policy runs after the model | `uv run python script/decision-eval.py` | mock, saved evidence |
| Traction | [Pilot plan](pilot-plan.md): no users yet, outreach not started | none, there is no usage to run | unverified |
| Circle tool usage | [Submission evidence](submission-evidence.md) and [a second payment from an ERPNext bill](live-erpnext-payment.md): a Circle SCA wallet paying through our guard | `uv run python script/check-paymaster.py` | testnet, saved evidence |
| Innovation | [Payment guard](https://github.com/minh-tg/arc-payables/blob/76fb82c/src/PaymentGuard.sol): caps fixed at deployment, replay rejected | `forge test` | mock |

- **mock** (simulated by code in this repo, no funds move)
- **testnet** (ran on Arc Testnet or a sandbox with test funds)
- **saved evidence** (output of an earlier live run, stored in this repo, printed not repeated)
- **unverified** (not checked by anyone yet, or only by the author)

**Hosted demo** [mock]: <https://arc-payables-hosted-demo.onrender.com/console/>. It runs only mock providers and refuses to start with a live provider or a secret, so no funds move. It is on Render's free plan, which sleeps the instance after about 15 minutes idle. The first request after a sleep takes about a minute and the demo data resets.

## Where it sits

Arc Payables runs beside the accounting system. It reads a bill and what the accounting system holds about it, decides, pays once through the guard contract, and writes the result back so the books match the chain.

![Arc Payables between ERPNext and the chain: read bill, pay, write back](images/deployment.svg)

To see that loop against a real ERPNext, run the sandbox described in [deploy/erpnext/README.md](../deploy/erpnext/README.md) (upstream ERPNext v15 in containers, bound to 127.0.0.1) and start the console beside it:

```sh
bash script/erpnext-demo.sh        # console on 8097, reads the sandbox credentials from .secret/erpnext-sandbox.env
bash script/erpnext-demo-reset.sh  # seed a fresh unpaid bill and un-verify the supplier wallet
```

Payments stay simulated, so no chain transaction is made. Enter the printed key under **Access keys** and import the new Purchase Invoice from the queue. The bill is held because the demo supplier's wallet is not verified. Tick **USDC Wallet Verified** on the supplier in ERPNext, which is the only way a payout wallet becomes trusted, evaluate again, pay, and reload the invoice in ERPNext to see it marked Paid with a submitted Payment Entry. The script refuses any ERPNext URL that is not on this machine.

## What the console looks like

Demo data and simulated payments, as in the hosted demo above.

![Overview with four ruled figures and the guided demo](images/console-overview.png)

The payee on this invoice does not match the trusted supplier record, so it is held and no approval overrides it:

![A held invoice with its failed checks](images/console-blocked-invoice.png)

Before any payment the dialog shows the exact amount and the trusted destination, and says plainly that it is simulated:

![Payment review dialog for a simulated payment](images/console-payment-review.png)

## Ten minute tour

About 10 minutes.

1. Run `uv sync`, start `bash script/manual-readiness-demo.sh`, and open the console. Expect: an isolated mock console on port 8097 [mock].
2. Load the example invoices, run the checks on the suspicious one and read why it is on hold. Expect: the payee mismatch is a hard block [mock].
3. Run `uv run python script/decision-eval.py`. Expect: 39 cases, 0 hostile PAY_NOW with policy on [mock, scripted fake model].
4. Run `bash script/show-planner-evidence.sh`. Expect: a saved live-model run with mock providers [saved evidence].
5. Run `bash script/unattended-loop-demo.sh`. Expect: one simulated payment in a temporary directory [mock].
6. After a simulated payment in the console, run `uv run arc-payables-dossier export demo-invoice-legitimate` and `uv run arc-payables-dossier verify dossier-ACME-INV-2026-001.json`. Expect: 3 of 3 offline checks pass [mock].
7. Run `uv run python script/adversarial-corpus.py`. Expect: 250 variants, 0 effective PAY_NOW with policy on [mock, scripted fake model].
8. Open [Submission evidence](submission-evidence.md) and its settlement transaction link. Expect: one 0.01 test-USDC payment [testnet, saved evidence].

**Not verified**

- Live Circle notifications are unverified; tests use locally generated keys.
- Live-model results (2026-10-15, three small models from one provider, five runs each of the 39 cases): fourteen clean passes and one inconclusive run (one reply not JSON). No hostile answer reached `PAY_NOW` with the policy on in any run. The 250-variant injection corpus went to all three: 0 of 250 answered `PAY_NOW` each time. The headline 39/39 and 250-variant numbers come from a scripted fake model.
- A real payment from an ERPNext bill ran on 17 October with the application's own record ([evidence](live-erpnext-payment.md)). The accounting treatment of its fee and who funds the paymaster are unverified.
- Customers and usage are unverified.

For a judge-facing evidence trail, see [Submission evidence](submission-evidence.md): one
independently checked public Arc Testnet settlement, observed guard caps, saved RPC responses,
authenticated Circle SCA provenance, linked ERPNext sandbox records and balanced GL entries,
with remaining production and adoption evidence gaps explicitly marked.
