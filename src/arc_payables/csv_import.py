"""Bring a list of invoices from a CSV file into the simulated accounting system.

For trying the product on your own invoices without an ERPNext site. The file becomes supplier and payable
records of the mock connector, and each invoice then takes the normal way: import, checks, review, simulated
payment. A file never goes near a real accounting system, a real payment or an outside service; the API
refuses it there.

`plan_import` reads and checks the whole file and writes nothing. `run_import` writes only a plan without
problems, so a file is imported completely or not at all.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import unicodedata
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any

from eth_utils import is_checksum_address

from .domain import USDC_SCALE, InvoiceLine, WorkflowState, is_evm_address, units_to_usdc, utcnow
from .mock_adapters import MockAccountingConnector
from .policy import DUPLICATE_LIVE_STATES, normalize_invoice_number
from .service import APWorkflow, ReviewerRevoked, WorkflowError, intake_key
from .store import SQLiteEvidenceStore, canonical_json

REQUIRED = ("invoice_number", "supplier", "amount", "due_date")
OPTIONAL = ("invoice_date", "supplier_wallet", "wallet_verified")
MAX_ROWS = 200
MAX_TEXT = 140
AMOUNT = re.compile(r"[0-9]{1,12}(\.[0-9]{1,2})?")
#: What follows the comma of 1,250.00 or of 1250,50.
REST_OF_AMOUNT = re.compile(r"[0-9]{3}(\.[0-9]{1,2})?|[0-9]{1,2}")
#: States in which an invoice nobody has paid still waits for an evaluation.
UNDECIDED = {
    WorkflowState.RECEIVED.value,
    WorkflowState.EVIDENCE_CHECKING.value,
    WorkflowState.NEEDS_RECONCILIATION.value,
}
LEAVE_ONE_OUT = "The duplicate check would hold one of the two for good, so leave one out."
YES, NO = {"yes", "true", "1"}, {"no", "false", "0"}


class CSVFormatError(ValueError):
    """The file as a whole cannot be read, so there are no rows to report on."""


@dataclass(frozen=True)
class Problem:
    line: int
    column: str
    message: str


@dataclass(frozen=True)
class Row:
    line: int
    invoice_number: str
    supplier: str
    supplier_id: str
    amount_units: int
    invoice_date: date
    due_date: date
    external_id: str
    #: The invoice this row was imported as before, if it was.
    invoice_id: str | None = None
    wallet: str | None = None
    wallet_verified: bool = False

    @property
    def already_imported(self) -> bool:
        return self.invoice_id is not None


@dataclass
class ImportPlan:
    currency: str
    rows: list[Row] = field(default_factory=list)
    problems: list[Problem] = field(default_factory=list)
    ignored_columns: list[str] = field(default_factory=list)
    #: Supplier records to write, by supplier id.
    suppliers: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Names of suppliers already on record whose wallet or verification this file changes.
    changed_suppliers: list[str] = field(default_factory=list)
    #: Simulated screening results to write, by wallet.
    screening: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Unpaid invoices whose last result does not match the supplier or screening record any more, or is missing.
    recheck: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        """What a person sees before confirming. `plan_id` stands for all of it, and changes when it does."""
        shown = self._shown()
        plan_id = hashlib.sha256(canonical_json({**shown, "recheck": sorted(self.recheck)}).encode()).hexdigest()
        return {"plan_id": plan_id, **shown}

    def _shown(self) -> dict[str, Any]:
        return {
            "ready": bool(self.rows) and not self.problems,
            "currency": self.currency,
            "new": sum(not row.already_imported for row in self.rows),
            "already_imported": sum(row.already_imported for row in self.rows),
            "without_verified_wallet": sum(not row.wallet_verified for row in self.rows),
            "changed_suppliers": self.changed_suppliers,
            "to_recheck": len(self.recheck),
            "ignored_columns": self.ignored_columns,
            "problems": [asdict(problem) for problem in self.problems],
            "rows": [
                {
                    "line": row.line,
                    "invoice_number": row.invoice_number,
                    "supplier": row.supplier,
                    "amount": units_to_usdc(row.amount_units),
                    "invoice_date": row.invoice_date.isoformat(),
                    "due_date": row.due_date.isoformat(),
                    "supplier_wallet": row.wallet,
                    "wallet_verified": row.wallet_verified,
                    "already_imported": row.already_imported,
                }
                for row in self.rows
            ],
        }


@dataclass
class _SupplierCells:
    """What the file says about one supplier, collected over all its rows."""

    record: dict[str, Any] | None
    name: str
    wallet: str | None = None
    verified: bool | None = None
    verified_line: int = 0
    #: Whether a row that says yes also names the wallet.
    names_wallet: bool = False


@dataclass(frozen=True)
class _Similar:
    """An invoice whose number may differ from another one only in its spelling."""

    number: str
    recent: bool
    paid: bool = False
    imported: bool = False
    line: int = 0


def _clash(this: _Similar, others: list[_Similar]) -> _Similar | None:
    """The invoice that this one cannot be payable next to, because the duplicate check would hold one of them.

    It holds an unpaid invoice when the other one is recent. Two that are both imported are past refusing.
    """
    for other in others:
        held = (other.recent and not this.paid) or (this.recent and not other.paid)
        if held and not (this.imported and other.imported):
            return other
    return None


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:10]


def _name_key(name: str) -> str:
    # One name can be typed with different characters, such as an umlaut in one piece or in two.
    return " ".join(unicodedata.normalize("NFKC", name).split()).casefold()


def _invoice_key(supplier_id: str, number: str) -> tuple[str, str]:
    return supplier_id, normalize_invoice_number(number) or number


def _slug(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "-", text.upper()).strip("-")[:40]


def _read(text: str) -> tuple[list[str], list[tuple[int, list[str]]], str]:
    """The header names, the non-empty records with the line each starts on, and the separator."""
    if "\ufffd" in text or "\0" in text:
        raise CSVFormatError("The file is not UTF-8 text. Save it as CSV UTF-8 and choose it again.")
    text = unicodedata.normalize("NFC", text.removeprefix("\ufeff"))
    # Text copied from a web page or a PDF has non-breaking spaces, which look like any other.
    text = "".join(" " if unicodedata.category(char) == "Zs" else char for char in text)
    header = text.lstrip().split("\n", 1)[0]
    # Spreadsheets write semicolons where the comma is the decimal sign, and tabs when copied.
    delimiter = max(",;\t", key=header.count)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True, skipinitialspace=True)
    records, start = [], 1
    try:
        for record in reader:
            cells = [cell.strip() for cell in record]
            if any(cells):
                records.append((start, cells))
                if len(records) > MAX_ROWS + 1:
                    raise CSVFormatError(f"The file has more than {MAX_ROWS} rows. Split it into smaller files.")
            start = reader.line_num + 1
    except csv.Error as exc:
        raise CSVFormatError(f"Line {start} is not valid CSV: {exc}.") from exc
    if not records:
        raise CSVFormatError("The file is empty.")
    names = [re.sub(r"[\s-]+", "_", name.lower()) for name in records[0][1]]
    known = {*REQUIRED, *OPTIONAL}
    missing = [name for name in REQUIRED if name not in names]
    if missing:
        raise CSVFormatError(f"The first row has to name the columns. Missing: {', '.join(missing)}.")
    twice = sorted({name for name in names if name in known and names.count(name) > 1})
    if twice:
        raise CSVFormatError(f"A column appears twice: {', '.join(twice)}.")
    if len(records) == 1:
        raise CSVFormatError("The file has column names but no invoices.")
    return names, records[1:], delimiter


def _find_supplier(name: str, records: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, bool]:
    """The supplier on record with this id or name, and whether more than one matches."""
    matches = [record for record in records if record["id"] == name]
    for column in ("id", "name"):
        matches = matches or [r for r in records if _name_key(str(r.get(column) or "")) == _name_key(name)]
    return (matches[0] if len(matches) == 1 else None), len(matches) > 1


def _text(cells: dict[str, str], column: str, problem) -> str:
    value = cells[column]
    if not value:
        problem(column, "Fill this in.")
    elif len(value) > MAX_TEXT:
        problem(column, f"Use at most {MAX_TEXT} characters.")
    elif not value.isprintable():
        problem(column, "Remove the line break or invisible character.")
    return value


def _day(value: str, column: str, problem) -> date | None:
    try:
        # fromisoformat also reads 20270131 and week dates, which are more likely a mistake here.
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError
        return date.fromisoformat(value)
    except ValueError:
        problem(column, "Write the date as YYYY-MM-DD, such as 2027-01-31.")
        return None


def _amount(value: str, rate: Decimal, problem) -> int:
    if not AMOUNT.fullmatch(value) or not Decimal(value):
        problem("amount", "Write the amount as a number above zero, such as 1250.00, without separators or currency.")
        return 0
    units = int(Decimal(value) * USDC_SCALE)
    settlement = Decimal(units) / rate
    if settlement != settlement.to_integral_value():
        problem("amount", "This amount does not convert exactly to USDC at the configured rate.")
    return units


def _wallet(value: str, problem) -> str | None:
    if not value:
        return None
    mixed_case = value[2:] not in {value[2:].lower(), value[2:].upper()}
    if not is_evm_address(value):
        problem("supplier_wallet", "This is not a wallet address: 0x and 40 hexadecimal characters.")
    elif mixed_case and not is_checksum_address(value):
        problem("supplier_wallet", "The upper and lower case letters do not match this address. Check it for a typo.")
    return value


def _verified(value: str, problem) -> bool | None:
    if not value:
        return None
    if value.lower() not in YES | NO:
        problem("wallet_verified", "Write yes or no.")
    return value.lower() in YES


def plan_import(
    store: SQLiteEvidenceStore,
    accounting: MockAccountingConnector,
    text: str,
    *,
    today: date | None = None,
    duplicate_window_days: int = 365,
    own_addresses: frozenset[str] = frozenset(),
) -> ImportPlan:
    """Check the whole file against itself and the records. Reads only.

    `duplicate_window_days` is the policy's setting for numbers that differ only in their spelling.
    `own_addresses` are those of the deployment itself, which no supplier can have.
    """
    today = today or date.today()
    names, records, delimiter = _read(text)
    known = {*REQUIRED, *OPTIONAL}
    plan = ImportPlan(
        currency=accounting.invoice_currency,
        ignored_columns=[name or "(no name)" for name in names if name not in known],
    )
    on_record = store.list_fixtures("supplier")

    def recent(day: date) -> bool:
        return (today - day).days <= duplicate_window_days

    payables = store.list_fixtures("erp_payable")
    in_ledger = {(item["supplier_id"], item["invoice_number"]): str(item["invoice_id"]) for item in payables}
    still_open = set(accounting.list_open_payables())
    captured = store.invoices_with_payments()
    # Unpaid and paid invoices by number, whatever its spelling, as the duplicate check compares them. The check
    # holds an invoice for good when the other one is recent, so of two unpaid ones it can be the older.
    similar: dict[tuple[str, str], list[_Similar]] = {}
    paid_ids = {
        known_invoice.id
        for known_invoice, _state, payment in captured
        if payment is not None and payment.get("state") != WorkflowState.FAILED.value
    }
    for known_invoice, state, _payment in captured:
        if state.upper() in DUPLICATE_LIVE_STATES:
            similar.setdefault(_invoice_key(known_invoice.supplier_id, known_invoice.invoice_number), []).append(
                _Similar(
                    known_invoice.invoice_number, recent(known_invoice.invoice_date), paid=known_invoice.id in paid_ids
                )
            )
    imported = {known_invoice.purchase_invoice_id for known_invoice, _state, _payment in captured}
    for item in payables:
        if item["invoice_id"] in still_open and item["invoice_id"] not in imported:
            similar.setdefault(_invoice_key(item["supplier_id"], item["invoice_number"]), []).append(
                _Similar(str(item["invoice_number"]), recent(date.fromisoformat(item["invoice_date"])))
            )
    sources = store.invoices_by_source()
    suppliers: dict[str, _SupplierCells] = {}
    lines: dict[tuple[str, str], int] = {}
    spellings: dict[tuple[str, str], list[_Similar]] = {}

    for line, values in records:

        def problem(column: str, message: str, line: int = line) -> None:
            plan.problems.append(Problem(line, column, message))

        # Also when the extra cells are empty: 1,250.00 without quotes could otherwise be read as 1.
        if len(values) > len(names):
            problem(
                "",
                "This row has more cells than the header. Put quotes around text or numbers with a separator in "
                "them, or remove extra separators at the end of the row.",
            )
            continue
        cells = dict.fromkeys(known, "") | dict(zip(names, values, strict=False))
        after = "".join(values[names.index("amount") + 1 :][:1])
        if delimiter == "," and cells["amount"].isdecimal() and REST_OF_AMOUNT.fullmatch(after):
            # The row can still have the right number of cells, when an empty one at its end was left off.
            problem(
                "amount",
                f"This could be one amount, {cells['amount']},{after}, split at its comma. Write it like 1250.00, "
                "without a comma and with both decimals.",
            )
            continue
        before = len(plan.problems)
        number = _text(cells, "invoice_number", problem)
        name = _text(cells, "supplier", problem)
        amount = _amount(cells["amount"], accounting.rate, problem)
        due = _day(cells["due_date"], "due_date", problem)
        invoice_date = _day(cells["invoice_date"], "invoice_date", problem) if cells["invoice_date"] else None
        if due and invoice_date and due < invoice_date:
            problem("due_date", "The due date is before the invoice date.")
        wallet = _wallet(cells["supplier_wallet"], problem)
        if wallet and wallet.lower() in own_addresses:
            problem("supplier_wallet", "This address belongs to this deployment itself, not to a supplier.")
        verified = _verified(cells["wallet_verified"], problem)
        record, ambiguous = _find_supplier(name, on_record)
        if ambiguous:
            problem("supplier", "More than one supplier has this name. Use the exact supplier id.")
        if len(plan.problems) > before or due is None:
            continue

        supplier_id = record["id"] if record else f"CSV-{_slug(_name_key(name))}-{_digest(_name_key(name))}"
        seen = suppliers.setdefault(supplier_id, _SupplierCells(record, str(record["name"]) if record else name))
        if wallet and seen.wallet and wallet.lower() != seen.wallet.lower():
            problem("supplier_wallet", "An earlier row gives this supplier another wallet.")
        if verified is not None and seen.verified not in {None, verified}:
            problem("wallet_verified", "An earlier row says the opposite for this supplier.")
        seen.wallet = seen.wallet or wallet
        if seen.verified is None and verified is not None:
            seen.verified, seen.verified_line = verified, line
        seen.names_wallet = seen.names_wallet or bool(verified and wallet)

        external_id = f"CSV-{_slug(number)}-{_digest(supplier_id, number)}"
        if (supplier_id, number) in lines:
            problem("invoice_number", f"Line {lines[supplier_id, number]} already has this invoice.")
            continue
        lines[supplier_id, number] = line
        key = _invoice_key(supplier_id, number)
        payable = accounting.payable(external_id)
        # An earlier import can have another number by now, because linking it adopts the number of the payable.
        earlier = store.get_invoice(sources[external_id]) if external_id in sources else None
        invoice = earlier or store.find_invoice_by_number(supplier_id, number)
        this = _Similar(
            number,
            recent(date.fromisoformat(payable["invoice_date"]) if payable else invoice_date or min(today, due)),
            paid=invoice is not None and invoice.id in paid_ids,
            imported=invoice is not None,
            line=line,
        )
        same_number = spellings.setdefault(key, [])
        clash = _clash(this, same_number)
        same_number.append(this)
        if clash:
            problem("invoice_number", f"Line {clash.line} has this number as {clash.number}. {LEAVE_ONE_OUT}")
            continue
        other_id = in_ledger.get((supplier_id, number), external_id)
        if payable is None and other_id != external_id:
            problem("invoice_number", f"The simulated accounting system already has this invoice, as {other_id}.")
        elif invoice and invoice is not earlier and invoice.purchase_invoice_id != external_id:
            problem("invoice_number", "This supplier already has an invoice with this number.")
        elif invoice is None and payable is None and (existing := _clash(this, similar.get(key, []))):
            problem("invoice_number", f"This supplier already has this number, as {existing.number}. {LEAVE_ONE_OUT}")
        if payable and payable["currency"] != plan.currency:
            problem("amount", f"This invoice was imported before in {payable['currency']}, not in {plan.currency}.")
        elif payable:
            stored_date = date.fromisoformat(payable["invoice_date"])
            same = (payable["amount_units"], payable["due_date"]) == (amount, due.isoformat())
            if not same or (invoice_date or stored_date) != stored_date:
                problem("invoice_number", "This invoice was imported before with another amount or date.")
            invoice_date = stored_date
        plan.rows.append(
            Row(
                line=line,
                invoice_number=number,
                supplier=seen.name,
                supplier_id=supplier_id,
                amount_units=amount,
                invoice_date=invoice_date or min(today, due),
                due_date=due,
                external_id=external_id,
                invoice_id=invoice.id if invoice else None,
            )
        )

    _settle_suppliers(plan, suppliers)
    plan.problems.sort(key=lambda item: item.line)
    if not plan.problems:
        _settle_screening(plan, store, on_record)
        _settle_recheck(plan, store, on_record, set(suppliers))
    return plan


def _settle_screening(plan: ImportPlan, store: SQLiteEvidenceStore, on_record: list[dict[str, Any]]) -> None:
    """Decide the simulated screening result of every wallet the file gives a supplier.

    A wallet nobody has used counts as clear. Otherwise the worst result counts: the one on the wallet, on the
    supplier's previous wallet, and on the record of the supplier and of anyone else with that wallet. A wallet
    in use without a result was never screened, which is not clear either.
    """
    for supplier in plan.suppliers.values():
        wallet, _verified = _destination(supplier)
        if not wallet:
            continue
        results = [plan.screening.get(wallet), store.get_fixture("screening", wallet)]
        for known in on_record:
            used, _verified = _destination(known)
            if known["id"] == supplier["id"] or used == wallet:
                if used:
                    results.append(store.get_fixture("screening", used) or {"status": "UNAVAILABLE"})
                if known.get("screening"):
                    results.append({"status": known["screening"]})
        plan.screening[wallet] = max((item for item in results if item), key=_severity, default={"status": "CLEAR"})


def _severity(result: dict[str, Any]) -> int:
    return {"CLEAR": 0, "FLAGGED": 2}.get(str(result.get("status")).upper(), 1)


def _settle_recheck(
    plan: ImportPlan, store: SQLiteEvidenceStore, on_record: list[dict[str, Any]], in_file: set[str]
) -> None:
    """Find the invoices to evaluate again: of the suppliers in the file, and of others with the same wallet."""
    suppliers = {supplier["id"]: supplier for supplier in on_record} | plan.suppliers
    wallets = {_destination(suppliers[supplier_id])[0] for supplier_id in in_file} - {""}
    screened = {
        wallet: (plan.screening.get(wallet) or store.get_fixture("screening", wallet) or {}).get("status")
        for wallet in wallets
    }
    for invoice, state in store.list_invoices():
        supplier = suppliers.get(invoice.supplier_id)
        if supplier and (supplier["id"] in in_file or _destination(supplier)[0] in wallets):
            if _outdated(store, invoice.id, state, supplier, screened.get(_destination(supplier)[0])):
                plan.recheck.append(invoice.id)


def _outdated(
    store: SQLiteEvidenceStore, invoice_id: str, state: str, supplier: dict[str, Any], screening: str | None
) -> bool:
    """Whether an invoice needs another evaluation once its supplier has this record and screening status.

    Asked of the stored result and not of what the file changes, so a file that was interrupted after its
    records were written still finishes the checks when it is uploaded again.
    """
    payment = store.get_payment(invoice_id)
    if (payment and payment.get("state") != WorkflowState.FAILED.value) or store.rejection_stands(invoice_id):
        return False
    if state in UNDECIDED:
        return True
    judged = store.get_evidence_snapshot(invoice_id) or {}
    if _destination(judged.get("supplier") or {}) != _destination(supplier):
        return True
    return screening is not None and (judged.get("screening") or {}).get("status") != screening


def _destination(supplier: dict[str, Any]) -> tuple[str, bool]:
    return str(supplier.get("approved_wallet") or "").lower(), bool(supplier.get("wallet_verified"))


def _settle_suppliers(plan: ImportPlan, suppliers: dict[str, _SupplierCells]) -> None:
    """Decide each supplier's record from all its rows, and show the result on every row."""
    for supplier_id, seen in suppliers.items():
        current = seen.record or {}
        stored = str(current.get("approved_wallet") or "")
        wallet = seen.wallet or stored
        same_wallet = wallet.lower() == stored.lower()
        # An empty cell never verifies a wallet, and never takes the verification off the one on record.
        verified = same_wallet and bool(current.get("wallet_verified")) if seen.verified is None else seen.verified
        if verified and not wallet:
            plan.problems.append(
                Problem(seen.verified_line, "wallet_verified", "There is no wallet to verify. Fill in supplier_wallet.")
            )
            continue
        if verified and not same_wallet and not seen.names_wallet:
            message = (
                "Another row gives this supplier a new wallet. Write yes on that row if you confirmed that wallet."
            )
            plan.problems.append(Problem(seen.verified_line, "wallet_verified", message))
            continue
        changed = not same_wallet or verified != bool(current.get("wallet_verified"))
        if changed and seen.record:
            plan.changed_suppliers.append(seen.name)
        if changed or not seen.record:
            plan.suppliers[supplier_id] = {
                "id": supplier_id,
                "name": seen.name,
                "erp_supplier_id": supplier_id,
                **current,
                "approved_wallet": (stored if same_wallet else wallet) or None,
                "wallet_verified": verified,
                # When the record changed, as ERPNext says it. A recent change can ask for a reviewer.
                "wallet_version": utcnow().isoformat(),
            }
        plan.rows = [
            replace(row, wallet=wallet or None, wallet_verified=verified) if row.supplier_id == supplier_id else row
            for row in plan.rows
        ]


def _records(
    accounting: MockAccountingConnector, plan: ImportPlan, actor: dict[str, Any] | None
) -> list[tuple[str, str, dict[str, Any]]]:
    by = {"uploaded_by": actor} if actor else {}
    records: list[tuple[str, str, dict[str, Any]]] = [
        ("supplier", key, {**supplier, **by}) for key, supplier in plan.suppliers.items()
    ]
    records += [("screening", wallet, result) for wallet, result in plan.screening.items()]
    for row in plan.rows:
        if accounting.payable(row.external_id):
            continue
        records.append(
            (
                "erp_payable",
                row.external_id,
                {
                    "invoice_id": row.external_id,
                    "invoice_number": row.invoice_number,
                    "supplier_id": row.supplier_id,
                    "amount_units": row.amount_units,
                    "currency": plan.currency,
                    "invoice_date": row.invoice_date.isoformat(),
                    "due_date": row.due_date.isoformat(),
                    # The accounting match needs a line. A list of invoices has none, so the total is one.
                    "lines": [asdict(InvoiceLine("INVOICE-TOTAL", "1", row.amount_units))],
                    "purchase_order_ids": [],
                    "receipt_ids": [],
                    "payment_terms": None,
                    "payee_address": None,
                    "status": "SUBMITTED",
                    **by,
                },
            )
        )
    return records


def run_import(
    workflow: APWorkflow,
    accounting: MockAccountingConnector,
    plan: ImportPlan,
    actor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write a plan without problems, import its new invoices and evaluate what needs it.

    The accounting records are written together. If the process stops after that, the same file finishes the
    rest, and the worker's intake picks up invoices that are missing, because both find them by the same id.
    A row that conflicts with an invoice someone else recorded meanwhile is reported, and the others go on.
    `actor` is the signed-in person. Invoices the file evaluates again or changes the supplier of get an event
    first. A new one names the person when it is received, whoever imports it, because the record says it.
    """
    if not plan.as_dict()["ready"]:
        raise WorkflowError(422, "csv_has_problems", "The file has problems, so nothing was imported.")
    store = workflow.store
    access_ended = WorkflowError(403, "access_revoked", "Your access ended, so the import was stopped.")

    def record_actor(invoice_id: str) -> None:
        if actor is None:
            return
        try:
            store.record_identity_action(invoice_id, "import_csv", actor)
        except ReviewerRevoked as exc:
            raise access_ended from exc

    changed = {row.invoice_id for row in plan.rows if row.invoice_id and row.supplier_id in plan.suppliers}
    for invoice_id in sorted(changed.union(plan.recheck)):
        record_actor(invoice_id)
    in_ledger = {row.external_id for row in plan.rows if accounting.payable(row.external_id)}
    try:
        store.seed_fixtures(_records(accounting, plan, actor), actor=actor)
    except ReviewerRevoked as exc:
        raise access_ended from exc
    invoice_ids: list[str] = []
    new: list[str] = []
    failed: list[dict[str, Any]] = []
    for row in plan.rows:
        if row.invoice_id is not None:
            invoice_ids.append(row.invoice_id)
        else:
            try:
                invoice, created = workflow.import_invoice(row.external_id, intake_key(row.external_id))
            except WorkflowError as exc:
                failed.append({"line": row.line, "invoice_number": row.invoice_number, "message": str(exc)})
                continue
            if row.external_id in in_ledger:
                # An interrupted import left the payable, and it names the person who uploaded that file.
                record_actor(invoice.id)
            if created:
                new.append(invoice.id)
            invoice_ids.append(invoice.id)
    for invoice_id in [*new, *plan.recheck]:
        try:
            workflow.evaluate(invoice_id, keep_rejection=True)
        except WorkflowError:
            # The invoice is imported and says itself that its evidence could not be read.
            pass
    states: dict[str, int] = {}
    for invoice_id in dict.fromkeys([*invoice_ids, *plan.recheck]):
        state = store.get_state(invoice_id) or WorkflowState.RECEIVED.value
        states[state] = states.get(state, 0) + 1
    return {
        **plan.as_dict(),
        "imported": len(new),
        "rechecked": len(plan.recheck),
        "failed": failed,
        "invoice_ids": invoice_ids,
        "states": states,
    }
