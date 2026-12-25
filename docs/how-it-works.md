# How it works

## Three rules

Three rules shape the code:

1. **The destination comes from the supplier record.** A payee address printed on the invoice is
   evidence. It is never used as a payment destination, and no approval can substitute another
   address.
2. **The amount is bounded by a contract.** `PaymentVault` holds the money for suppliers and has spending
   caps that are fixed at deployment. No payment can exceed them, whatever this service got wrong.
   [What a stolen server can still do](#what-a-stolen-server-can-still-do) is spend up to them.
3. **The record is append-only.** Each decision is appended to one hash chain and signed, so the
   history can be checked later instead of trusted. Noticing that the newest entries were deleted needs
   the chain's head recorded somewhere else ([Audit-chain anchor](audit-anchor.md)).

The agent proposes a payment. It cannot authorize one: the permit it needs is signed by a separate
key held only by the payment service, and the guard executes only the transfer that permit
describes.

Most agent payment projects keep the spending limit in the service that calls the wallet API. Move
it into a contract and the failure mode changes, because the worst a bad decision can then do is
spend what the contract already permitted.

### What a stolen server can still do

The service has two keys: access to the paying wallet, and the key that signs permits.

| Someone has | What they can take |
| --- | --- |
| The paying wallet only | What the wallet holds for gas. The contract pays nothing without a signed permit. |
| The signing key only | Nothing. Only the wallet named in a permit can use it. |
| Both, which is the whole server | One budget per period, to any address, until someone pauses the contract. |

The budget starts again at fixed times, so around such a moment two budgets can go out shortly after one
another. Choose `PAYMENT_VAULT_EPOCH_CAP` so that you can afford to lose twice that amount.

The treasurer key can take out everything, without a limit. The service never needs it, so keep it offline.

## What it does

Given a Purchase Invoice in ERPNext, it:

- imports the invoice and matches amount, currency, supplier, line items and links against the payable
- checks the purchase order and receipt behind it, plus duplicates, screening, due date, amount limit
  and treasury reserve
- pays if every check passes, or escalates to a human with the reason
- writes the result back as a Payment Entry, expensing the network fee separately so the supplier
  receives the authorized amount exactly

It also orders the queue when the balance cannot cover every invoice (`GET /plan`), reports where the
balance stops covering what is due (`GET /forecast`), and re-screens counterparties on a schedule so
a change in risk blocks later payments (`GET /suppliers`).

`arc-payables-reconcile` compares every recorded payment with the guard's own settlement log and
reports the disagreements it can prove, keeping a proven fault separate from an unresolved question
(see [docs/production-settlement.md](production-settlement.md)).

A console at `/console` reads all of it. No screen is available only in the browser; each one calls
the documented API.

**Scope:** USDC only. Arc Testnet by default; Arc mainnet is opt-in and needs an explicit
acknowledgement that the guard contract is unaudited ([docs/mainnet.md](mainnet.md)). What has been verified against live systems, and what
has not, is in [Security and integration limitations](limitations.md).
[HISTORY.md](../HISTORY.md) records where the project started.

## What is implemented

- FastAPI endpoints with generated OpenAPI at `/docs` and `/openapi.json`.
- SQLite migrations, explicit workflow states, append-only event history, invoice/payment uniqueness, request idempotency, and durable payment/ERP links.
- Evidence comparison for Supplier, Purchase Invoice, PO lines, Purchase Receipt quantities, duplicates, invoice payee, address screening, due dates/terms, early discounts, amount limits, and treasury reserve.
- `AccountingConnector`, `PaymentProvider`, `EvidenceStore`, `DecisionAgent`, and `CurrencyConverter` boundaries, with local mocks and vendor adapters.
- Circle Developer-Controlled Wallets adapter and a Foundry one-time payment guard. The real payment provider targets only `ARC-TESTNET` and verifies chain ID `5042002` before reads or writes.
- Frappe/ERPNext REST API v1 adapter. It creates/submits a standard Payment Entry only after Circle reports `COMPLETE`; ERP writeback retry never resubmits a blockchain payment.
- Mock seed data: an eligible supplier invoice and a suspicious invoice with an attacker payee, amount/PO mismatch, and insufficient receipt evidence, each backed by a separate simulated ERP record, plus an importable ERP invoice for the `POST /invoices/import` path.

## Workflow states and safety behavior

`RECEIVED → EVIDENCE_CHECKING → ELIGIBLE | WAITING | HELD | ESCALATED → AUTHORIZED → SUBMITTED → CONFIRMED → ERP_PENDING | ERP_RECORDED`.

`FAILED` and `NEEDS_RECONCILIATION` are terminal/manual-resolution paths. Database unique constraints serialize duplicate invoice/payment creation. A timeout after a transaction submission never starts a second payment blindly. ERP writeback retry is a separate `/invoices/{id}/payment/erp-writeback` request and cannot resubmit funds; while a writeback lease is held it returns `409 erp_writeback_in_progress` rather than reporting success. Human review is invoice-scoped, requires an authenticated reviewer token and explicit acknowledgement of each exception, and does not permit choosing a new destination address. Even after approval, the permit recipient is copied only from the Supplier record.

The authorization is bound to the evidence hash of the evaluated snapshot, which includes the treasury balance. If any material evidence changes between evaluation and payment (another payment moves the balance, the supplier record is edited, the ERP invoice amount is restated), payment returns `409 evidence_changed_after_evaluation`, records the fresh decision, and requires a new evaluation. A reviewer approval is likewise invalidated when the evidence it acknowledged changes. In the demo this means each invoice is an evaluate-then-pay cycle.

## Arc/Circle path and security

Two executors implement the same payment path: one call of `PaymentVault.pay` with a policy-signed permit. The flow can be exercised either way, and the authorization rules do not depend on which one runs:

* **Circle Developer-Controlled Wallets** (`PAYMENT_PROVIDER=circle`) keeps the payer key at Circle. This is the production-shaped option.
* **Local key** (`PAYMENT_PROVIDER=local`) holds the payer key in the environment. It checks the node's `eth_chainId` against the configured network, and exists so the path can be run and developed without Circle credentials. The contract and its caps are the same.

Both refuse to proceed on an unconfigured or incomplete setup, and neither has another way to pay a supplier, so the caps apply to every payment.

`forge test` runs random sequences of payments, withdrawals, time movements, pauses and theft attempts. After
every call it checks that the caps held, that the contract's own figures match what suppliers received, that
nothing was paid during a pause and that money left only as a payment or to the treasurer.
`script/check-vault-mutations.py` breaks 53 rules of the contract one at a time and expects a failing test for
each.

## Limits without a reviewer

| Setting | What may go out without a reviewer | Empty means |
| --- | --- | --- |
| `MAX_INVOICE_USDC` | one invoice | 1,000 USDC |
| `MAX_SUPPLIER_WEEK_USDC` | one supplier in 7 days | the same as `MAX_INVOICE_USDC` |
| `MAX_DAY_USDC` | everyone in 24 hours | five times `MAX_INVOICE_USDC` |

The last two stop a large bill from being paid as several small ones. Above them, the invoice waits for a
reviewer. Payments that a reviewer accepted don't count, failed ones don't either, and ones with an unclear
result do. Suppliers are matched by their record and by their wallet. An invoice counts once it is due, and one that
waits because of these limits goes on by itself when there is room again. Set the same values for the API and the
worker. These limits are part of the app. The contract enforces its own caps.

## Pausing the contract

The contract has its own pause, for an incident in which the app itself can't be trusted. Two keys belong to it,
both given at deployment and neither on the server:

- The **pauser** can stop payments and nothing else, so its key may be kept where it is quick to reach.
- The **treasurer** can start them again, and can take money out to its own address, also during a pause.

`docs/operations.md` has the commands.

Arc Canteen context and current official docs were checked before choosing the adapter:

- Arc Testnet chain ID: `5042002`; RPC: `https://rpc.testnet.arc.io`; testnet-only deployment.
- Arc's USDC ERC-20 interface: `0x3600000000000000000000000000000000000000`, 6 decimals. Arc also uses native USDC for gas at 18-decimal precision; this code uses ERC-20 6-decimal units for payment amounts and checks the native balance separately for gas.
- Circle Developer-Controlled Wallets list Arc Testnet and SCA support. The bundled Circle Wallets OpenAPI includes `ARC-TESTNET` for the contract-execution endpoint. The adapter uses that documented contract-call path, not a raw transfer or a wallet private key. It requires a Circle SCA whose wallet ID/address and chain are verified.
- `PaymentVault` verifies an EIP-712 policy signature bound to payer, token, trusted recipient, exact amount, evidence hash, unique payment ID, expiry, chain ID, and contract address. It marks the payment ID as used before it transfers from its own balance.
- A payment is one Circle operation, the call of the contract, with a durable UUID v4 idempotency key. The wallet approves nothing. If the result is unclear, the app asks Circle for the payment by its own number, and the contract whether the permit was used, before it sends anything again. If neither can tell, the invoice stays in `NEEDS_RECONCILIATION`.
- The model receives no signing credential or payment tool. The MVP contains no LLM adapter; `DecisionAgent` is deterministic and has no `PaymentProvider` reference. Invoice/OCR text is untrusted, hashed, and not retained as raw text.

Sources used: [Arc RPC endpoints](https://docs.arc.io/arc/references/rpc-endpoints), [Arc contract addresses](https://docs.arc.io/arc/references/contract-addresses), [Circle Wallets supported blockchains](https://developers.circle.com/wallets/supported-blockchains), [Circle dev-controlled transfers](https://developers.circle.com/wallets/dev-controlled/transfer-tokens-across-wallets), [Circle entity-secret sample](https://github.com/circlefin/w3s-entity-secret-sample-code), [Frappe REST API](https://docs.frappe.io/framework/user/en/api/rest), [ERPNext Payment Entry](https://docs.frappe.io/erpnext/payment-entry).
