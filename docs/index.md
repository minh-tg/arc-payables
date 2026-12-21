# Arc Payables

A self-hosted accounts payable agent that pays supplier invoices in USDC on
[Arc](https://arc.io). It reads a bill from your accounting system, checks it against the purchase
order, the receipt and the supplier record, pays it through a contract whose spending caps are fixed
at deployment, and books the payment back into the ledger.

![Overview screen of the operator console](images/console-overview.png)

Arc Testnet is the default. Arc mainnet is opt-in and needs an explicit acknowledgement that the
guard contract has not had an external audit. ERPNext is the built-in accounting connector; others
plug in as Python packages. [Limitations](limitations.md) lists what has been checked against live
systems and what has not.

## Start here

- [Run the demo locally](demo.md): the mock deployment, no accounts or keys, in a few minutes.
- [Try it in 15 minutes](try-it.md): a guided trial with a feedback form at the end.
- [How it works](how-it-works.md): each check, the workflow states, the guard contract and the
  Circle path.

## Run it for real

Every live part is configuration: a [guard and wallet on testnet](testnet.md) or
[mainnet](mainnet.md), an [ERPNext site](erpnext.md) or a [plug-in connector](connectors.md),
[OIDC sign-in](identity.md), [policy key custody](signing.md), and
[backups and alerts](operations.md). The
[deployment runbook](https://github.com/minh-tg/arc-payables/blob/main/deploy/arc-payables/README.md)
runs the API and the worker on one host.

The source, issues and releases are on
[GitHub](https://github.com/minh-tg/arc-payables).
