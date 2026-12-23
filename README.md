# Arc Payables

[![CI](https://github.com/minh-tg/arc-payables/actions/workflows/ci.yml/badge.svg)](https://github.com/minh-tg/arc-payables/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A self-hosted accounts payable agent that pays supplier invoices in USDC on
[Arc](https://arc.io). It reads a bill from your accounting system, checks it against the purchase
order, the receipt and the supplier record, pays it through a contract whose spending caps are fixed
at deployment, and books the payment back into the ledger.

![Overview screen of the operator console](docs/images/console-overview.png)

**Status.** Arc Testnet is the default. Arc mainnet is opt-in and needs an explicit acknowledgement
that the guard contract has not had an external audit ([docs/mainnet.md](docs/mainnet.md)). No
mainnet payment has been made yet. ERPNext is the built-in accounting connector; others plug in as
Python packages. What has been checked against live systems is listed in
[docs/limitations.md](docs/limitations.md).

## How a payment is decided

1. **The destination comes from the supplier record.** A wallet address printed on an invoice is
   kept as evidence and never paid. No approval can substitute another address.
2. **The amount is bounded by a contract.** Every transfer goes through `PaymentGuard`, which holds
   per-payment, per-epoch and per-recipient caps set at deployment. A bug in this service, or a
   compromised host, cannot spend past them.
3. **The record is append-only.** Each decision is appended to a per-invoice hash chain and signed,
   so the history can be checked later instead of trusted.

An invoice that fails a check stops at a person with the reason. A model, if you configure one, can
reorder the queue or hesitate; it cannot add a payment, change an amount or authorize anything.
[docs/how-it-works.md](docs/how-it-works.md) goes through each check and state.

## Try it

No accounts, keys or network access are needed. Payments and ledger entries are simulated, and every
screen says so.

**In a browser.** The [hosted demo](https://arc-payables-hosted-demo.onrender.com/console/) runs
mock providers only. It sleeps when idle, so the first load can take a minute.

**On your machine**, with Python 3.11 or newer and [uv](https://docs.astral.sh/uv/):

```sh
git clone https://github.com/minh-tg/arc-payables
cd arc-payables
uv sync
uv run uvicorn arc_payables.api:app
```

Open <http://127.0.0.1:8000/console/> and choose **Load demo invoices**. One invoice is clean and
pays; the other has a payee that disagrees with the supplier record and is held.

**In a container**, from the published image (amd64 and arm64):

```sh
docker run --rm -p 127.0.0.1:8000:8000 ghcr.io/minh-tg/arc-payables:latest
# open http://127.0.0.1:8000/console/
```

With no settings the container runs the same mock deployment, and its data is lost when it stops.
`deploy/arc-payables/docker-compose.demo.yml` builds the image from source instead.

[docs/demo.md](docs/demo.md) walks through the same flow with curl, and
[docs/try-it.md](docs/try-it.md) is a 15-minute trial with a feedback form at the end. It also shows how to
upload a CSV list of your own invoices, with simulated payments and no accounting system.

## Run it for real

Each live part is configuration. None of the credentials below are in this repository.

| Part | You provide | Guide |
| --- | --- | --- |
| Payment guard | A deployment of `PaymentGuard` with your caps and a policy signing key | [docs/testnet.md](docs/testnet.md) |
| Payer wallet | A Circle Developer-Controlled SCA wallet, or a local key on testnet | [docs/testnet.md](docs/testnet.md) |
| Accounting | An ERPNext site and a scoped API user, or a [plug-in connector](docs/connectors.md) | [docs/erpnext.md](docs/erpnext.md), [docs/accounting.md](docs/accounting.md) |
| Sign-in | An OIDC provider with MFA for staff and approvers | [docs/identity.md](docs/identity.md) |
| Policy key custody | An environment key, or a PKCS#11 token | [docs/signing.md](docs/signing.md) |
| Hosting | One host running the API and the worker on a shared SQLite volume | [deploy/arc-payables/README.md](deploy/arc-payables/README.md) |
| Backups and alerts | A backup destination and an alert webhook | [docs/operations.md](docs/operations.md) |

Copy [.env.example](.env.example) to start; it lists the common settings with a comment on each. The **Setup** screen
in the console lists what a deployment still needs and what stops working without it. Before the
first live payment, `uv run arc-payables-verify-arc` reads the chain, the guard and the wallet back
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
