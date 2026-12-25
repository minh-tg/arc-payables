# Arc Payables

[![CI](https://github.com/minh-tg/arc-payables/actions/workflows/ci.yml/badge.svg)](https://github.com/minh-tg/arc-payables/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

An accounts payable agent that can propose a payment but has no say in where the money goes or how much
it may spend. It reads bills from ERPNext, checks them against the purchase order, the receipt and the
supplier record, and pays suppliers in USDC on [Arc](https://arc.io). You host it yourself.

- The payee comes from the supplier record. A wallet address printed on an invoice is never paid, and
  approving the invoice does not change that.
- The money sits in a small contract, `PaymentVault`, and leaves it only against a signed permit, within
  caps per payment, per period and per recipient. Nobody can raise the caps after you deploy it. Someone
  who takes over the whole server can still
  [pay out up to those caps](docs/how-it-works.md#what-a-stolen-server-can-still-do), so choose them small.
- An invoice that fails a check waits for a person and says why.
- Every decision goes into a signed hash chain, so an edited entry shows up when you verify it. Deleted
  recent entries only show up if you also [publish the chain's head](docs/audit-anchor.md).

![A held invoice in the console, with the reason it was stopped](docs/images/console-held-invoice.png)

A language model is optional. It can reorder the queue or hold an invoice back. It can't add a payment,
change an amount or authorize one. [How it works](docs/how-it-works.md) goes through each check.

## Status

This is a prototype and no business runs it yet. It has paid invoices from an ERPNext sandbox with
test USDC on Arc Testnet. It has never made a mainnet payment, and nobody outside the project has audited
the contract, so mainnet is off until you [opt in](docs/mainnet.md).
[Limitations](docs/limitations.md) lists what was checked against live systems and what was not.

## Try it

You need Python 3.11 or newer and [uv](https://docs.astral.sh/uv/). No accounts or keys. Payments and
ledger entries are simulated, and every screen says so.

```sh
git clone https://github.com/minh-tg/arc-payables
cd arc-payables
uv sync
uv run uvicorn arc_payables.api:app
```

Open <http://127.0.0.1:8000/console/> and choose **Load example invoices**. One invoice is clean and
pays. The other names a payee that disagrees with the supplier record and is held.

To use your own invoices, upload a CSV: [docs/try-it.md](docs/try-it.md) has the steps and the columns.
[docs/demo.md](docs/demo.md) does the same flow with curl.

No container image is published yet. To run the demo in a container, build it from source and open
<http://127.0.0.1:8099/console/>:

```sh
docker compose -f deploy/arc-payables/docker-compose.demo.yml up --build
```

## Run it for real

Each live part is configuration. None of the credentials below are in this repository.

| Part | You provide | Guide |
| --- | --- | --- |
| Payment contract | A deployment of `PaymentVault` with your caps, a policy signing key and a treasurer key you keep offline | [docs/testnet.md](docs/testnet.md) |
| Paying wallet | Holds a little USDC for gas: a Circle Developer-Controlled SCA wallet, or a local key on testnet | [docs/testnet.md](docs/testnet.md) |
| Accounting | An ERPNext site and a scoped API user, or a [plug-in connector](docs/connectors.md) | [docs/erpnext.md](docs/erpnext.md), [docs/accounting.md](docs/accounting.md) |
| Sign-in | An OIDC provider with MFA for staff and approvers | [docs/identity.md](docs/identity.md) |
| Policy key custody | An environment key, or a PKCS#11 token | [docs/signing.md](docs/signing.md) |
| Hosting | One host running the API and the worker on a shared SQLite volume | [deploy/arc-payables/README.md](deploy/arc-payables/README.md) |
| Backups and alerts | A backup destination and an alert webhook | [docs/operations.md](docs/operations.md) |

Copy [.env.example](.env.example) to start; it lists the common settings with a comment on each. The **Setup** screen
in the console lists what a deployment still needs and what stops working without it. Before the
first live payment, `uv run arc-payables-verify-arc` reads the chain, the contract and the wallet back
and lists anything missing, without signing.

## Documentation

| Page | What it covers |
| --- | --- |
| [How it works](docs/how-it-works.md) | Checks, workflow states, the guard contract and the Circle path |
| [Decision layers](docs/decision-layers.md) | The optional model, payment ordering, forecasts and counterparty screening |
| [Operator console](docs/console.md) | Every screen and what it reads |
| [Running unattended](docs/worker.md) | The worker loop, autopay and Prometheus metrics |
| [Paying on Arc Testnet](docs/testnet.md) | Deploying a guard and sending a first real payment |
| [Arc mainnet](docs/mainnet.md) | The mainnet gate, guard deployment and first-payment checks |
| [ERPNext connector](docs/erpnext.md) | What it reads, what it writes and the account mapping |
| [Accounting connectors](docs/connectors.md) | Writing a connector for another ledger, with conformance tests |
| [Operations](docs/operations.md) | Backups, restore drills, alerting and reconciliation |
| [Limitations](docs/limitations.md) | What is verified live, what is not and what is not built |

## Develop

```sh
uv sync
forge build             # the Python suite drives the compiled guard, so build it first
uv run pytest -q
forge test
```

The suites are hermetic: no credentials, funded wallet or live third party. Read
[CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request, and
[SECURITY.md](SECURITY.md) to report a vulnerability. Changes are listed in
[CHANGELOG.md](CHANGELOG.md).

The project began as an entry to the Arc Canteen Hackathon (Tameion), and the console carried that
name until it was renamed Arc Payables. [docs/hackathon.md](docs/hackathon.md) keeps the judging
material and [HISTORY.md](HISTORY.md) the early history.

## License

[MIT](LICENSE)
