# Writing an accounting connector

Arc Payables reads payables from an accounting system and writes settlements back to it through
a connector. ERPNext (`frappe`) and a simulated ledger (`mock`) are built in. Any other system can
be added as a separate Python package, without changing this repository: install it next to Arc
Payables and set `ACCOUNTING_PROVIDER` to its name.

## What a connector is responsible for

The connector is the only part of the system that speaks the ledger's language. The workflow asks
it for evidence and hands it settlements; the deterministic policy, the guard contract and the
audit chain stay the same whatever ledger is behind it.

| Member | What the workflow relies on |
| --- | --- |
| `name` | The `ACCOUNTING_PROVIDER` value that selects it. |
| `list_open_payables()` | External ids of payables the ledger still owes. Discovery only says what to look at; the policy decides what is paid. |
| `import_invoice(external_id)` | An `InvoiceRecord` in USDC units plus the `AccountingEvidence` behind it. An unknown id raises `LookupError`. |
| `get_invoice_evidence(invoice)` | Fresh evidence for an invoice already captured: supplier, purchase orders, receipts, duplicate, payable status and the ledger's own amount, currency, number and lines. |
| `list_receivables()` | Expected inflows for the forecast. Return `[]` if the ledger has none. |
| `requires_measured_fee` | `True` when the ledger books the network fee and must wait for the measured figure. |
| `writeback_blocker()` | `None` when settlements can be recorded, otherwise a stable code such as `ACCOUNTING_MAPPING_INCOMPLETE`. The worker does not retry a blocker. |
| `record_payment(invoice, settlement)` | Book the supplier payment for exactly `settlement.amount_units`. Idempotent by `settlement.transaction_hash`: a second call returns the first entry with `already_existed=True`. |
| `record_fee(invoice, settlement)` | Book `settlement.fee_units` as this deployment's own expense, idempotently. Return `None` when the fee is 0. For a payment that failed on the blockchain only this is called, with `settlement.amount_units` 0. |
| `probe()` | One harmless read that proves the ledger is reachable; the Setup screen calls it. Optional on testnet, required on mainnet. |
| `configured` | Whether the connector has the settings it needs; `/ready` reports it. Optional on testnet, required on mainnet. |
| `supports_mainnet` | `True` only once the conformance kit passes against a real sandbox of your ledger. Arc mainnet refuses a connector without it. |

The protocol is `arc_payables.ports.AccountingConnector`. A `Settlement` carries the payment id,
transaction hash, the chain id the permit was signed for, the amount and fee in USDC units
(6 decimals), the time of the block it settled in and whether the payment was simulated. Use the chain id to name
the network in your references (Arc mainnet is `5042`, Arc Testnet `5042002`).

Three things the policy expects from evidence:

- **The supplier wallet comes from the ledger.** `SupplierRecord.approved_wallet` and
  `wallet_verified` must be read from the supplier record a person maintains. Never fill them from
  the invoice.
- **The payable status uses the workflow's words.** A payable that may be paid reports
  `SUBMITTED`, `UNPAID` or `OVERDUE`. Anything else, such as `PAID`, `PARTLY PAID`, `DRAFT` or
  `CANCELLED`, is held.
- **The ledger's own record is reported as it is.** The `source_invoice_*` fields hold the ledger's
  amount, currency, number, supplier and lines, so the policy can compare them with the captured
  invoice. A converted or rounded figure there hides the mismatch the check exists to catch.

## Register it

Expose a factory that takes the settings and the store, and register it in your package's
`pyproject.toml`:

```toml
[project.entry-points."arc_payables.accounting_connectors"]
xero = "arc_payables_xero:create"
```

```python
def create(settings, store):
    return XeroConnector(XeroSettings())
```

`ACCOUNTING_PROVIDER=xero` then selects it, and an unknown name is refused with the list of
installed connectors. A package cannot take the name of a built-in connector.

## Its own settings

Read your connector's settings yourself, named with the connector's name as prefix
(`XERO_CLIENT_ID` for a connector named `xero`). Arc Payables refuses unknown setting names in
`.env` to catch typos, but it leaves names with an installed connector's prefix to that connector.
A typo that happens to carry the prefix is therefore not caught by Arc Payables, so validate your
own settings strictly. With pydantic-settings:

```python
class XeroSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="XERO_", env_file=".env", extra="ignore")
    client_id: str
    client_secret: SecretStr
```

## Prove it meets the contract

The package ships the checks every connector must pass. Subclass the contract in your test suite
and give it a harness that can create a payable in your ledger:

```python
import pytest
from arc_payables.testing.connector_contract import AccountingConnectorContract, Payable


class XeroSandbox:
    def __init__(self):
        self.connector = XeroConnector(XeroSettings())
        self.converter = USDCOnlyConverter(invoice_currency="USD")

    def add_payable(self) -> Payable:
        # Create a supplier with a verified wallet, a purchase order, a receipt and an unpaid bill.
        ...


class TestXero(AccountingConnectorContract):
    @pytest.fixture
    def ledger(self):
        return XeroSandbox()
```

The checks cover discovery, an import that agrees with the ledger's own record and passes the
policy's consistency check, evidence that matches the import, `LookupError` for an unknown payable,
idempotent payment and fee writes, a zero fee booking nothing, and a paid payable no longer being
open or payable. The built-in mock runs them in this repository's CI
(`tests/test_connector_contract_mock.py`).

## Mainnet

On Arc mainnet the connector decides where real USDC goes, because supplier wallets come from it.
Mainnet therefore starts only with a connector that declares `supports_mainnet = True` and has a
`configured` attribute and a `probe()` method. Set the flag only after the conformance kit passes
against a real sandbox of your ledger, never against local fixtures. ERPNext declares it; the mock
connector does not, and `ACCOUNTING_PROVIDER=mock` is refused on mainnet outright.

The check runs when the service builds the connector from `ACCOUNTING_PROVIDER`. Code that passes
its own connector object to `build_workflow`, as this repository's tests do, is not checked.
