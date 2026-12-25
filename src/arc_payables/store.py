from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from .domain import InvoiceLine, InvoiceRecord, WorkflowState, utcnow
from .security import recover_digest_signer

#: Previous-hash value for the first event in the chain.
GENESIS_HASH = "0x" + "00" * 32

#: Ceiling on how many live sessions one identity may hold. The table already has a global cap;
#: without a per-identity one, a single account can fill it and lock everyone else out. Reaching it
#: evicts that identity's oldest session rather than refusing the sign-in.
MAX_SESSIONS_PER_SUBJECT = 20


def _event_digest(event: dict[str, Any]) -> bytes:
    """Digest of one audit entry, including the exact stored payload text.

    Hashing the stored ``payload_json`` string rather than a re-serialised object means any
    edit to the persisted text is detected without depending on canonicalisation matching
    byte for byte on the verifier's side.
    """
    return hashlib.sha256(
        canonical_json(
            {
                "invoice_id": event["invoice_id"],
                "event_type": event["event_type"],
                "state": event["state"],
                "payload_json": event["payload_json"],
                "created_at": event["created_at"],
                "prev_hash": event["prev_hash"],
            }
        ).encode()
    ).digest()


def _json_default(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, tuple):
        return list(value)
    raise TypeError(f"Cannot encode {type(value).__name__}")


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=_json_default)


def _screening_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "supplier_id": row["supplier_id"],
        "wallet": row["wallet"],
        "status": row["status"],
        "tier": row["tier"],
        "provider": row["provider"],
        "dataset": row["dataset"],
        "response_hash": row["response_hash"],
        "matches": json.loads(row["matches_json"]) if row["matches_json"] else [],
        "reason": row["reason"],
        "source": row["source"],
        "checked_at": row["checked_at"],
    }


def invoice_to_dict(invoice: InvoiceRecord) -> dict[str, Any]:
    return asdict(invoice)


# States a decision may assign. Once an invoice has a payment row, a later decision must
# never move the invoice's workflow state back into one of these.
DECISION_STATES = {
    WorkflowState.RECEIVED.value,
    WorkflowState.EVIDENCE_CHECKING.value,
    WorkflowState.ELIGIBLE.value,
    WorkflowState.WAITING.value,
    WorkflowState.HELD.value,
    WorkflowState.ESCALATED.value,
}


def invoice_from_dict(raw: dict[str, Any]) -> InvoiceRecord:
    data = dict(raw)
    data["invoice_date"] = date.fromisoformat(data["invoice_date"])
    data["due_date"] = date.fromisoformat(data["due_date"])
    if data.get("discount_deadline"):
        data["discount_deadline"] = date.fromisoformat(data["discount_deadline"])
    if data.get("created_at"):
        data["created_at"] = datetime.fromisoformat(data["created_at"])
    else:
        data["created_at"] = utcnow()
    data["lines"] = tuple(
        InvoiceLine(
            item_code=line["item_code"],
            quantity=str(line["quantity"]),
            amount_units=int(line["amount_units"]),
            purchase_order_line_id=line.get("purchase_order_line_id"),
            receipt_line_ids=tuple(line.get("receipt_line_ids", ())),
        )
        for line in data.get("lines", ())
    )
    for key in ("purchase_order_ids", "receipt_ids"):
        data[key] = tuple(data.get(key, ()))
    return InvoiceRecord(**data)


class ReviewerRevoked(ValueError):
    """Reviewer revocation won the race against an approval/authorization write."""


class NetworkMismatch(RuntimeError):
    """The database holds another Arc network's records than the one configured."""


class PaymentsStopped(ValueError):
    """Someone stopped all payments, so nothing new may be authorized."""


class PaymentAttemptChanged(ValueError):
    """The invoice's live payment is no longer the attempt a write was about."""


class PaymentAlreadySettled(PaymentAttemptChanged):
    """Another request confirmed the payment. Its answer stands."""


#: The money has moved. From here a payment only goes on to the books, whatever a slower request reports.
SETTLED_STATES = frozenset(
    {WorkflowState.CONFIRMED.value, WorkflowState.ERP_PENDING.value, WorkflowState.ERP_RECORDED.value}
)


def payment_progress(payment: dict) -> tuple:
    """What changes when a payment is sent, confirmed or recorded in the ledger."""
    return tuple(
        payment.get(key)
        for key in (
            "payment_id",
            "state",
            "confirmation_status",
            "provider_transaction_id",
            "transaction_hash",
            # Counts every decision to send or withhold, because withholding again changes nothing else.
            "resume_decisions",
        )
    )


class ReviewPosition(NamedTuple):
    """Where an invoice stood when it was read: enough to notice that a person or a request moved it."""

    state: str | None
    reviews: str | None
    decision: str | None


class SamePersonAgain(ValueError):
    """A second person is needed, and this is the first one again."""


class InvoiceMovedOn(ValueError):
    """The invoice was reviewed, evaluated or paid by someone else before this write."""


class InvoiceIsPaid(InvoiceMovedOn):
    """The money for this invoice has moved, so the result it was paid on must stay."""


class InvoiceHasPayment(ValueError):
    """The invoice has a payment that went out or still can, so its amount and its bill must stay."""


class DuplicateInvoiceNumber(ValueError):
    """Raised when a supplier invoice number is already used by another invoice."""


class SQLiteEvidenceStore:
    """Durable evidence store with WAL readers and explicit SQLite write transactions."""

    def __init__(self, database_path: Path | str, audit_signer: Any | None = None):
        self.path = Path(database_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._audit_signer = audit_signer

    def set_audit_signer(self, signer: Any | None, *, retired_addresses: tuple[str, ...] = ()) -> None:
        """Attach the key that signs audit entries, once at start-up.

        Optional: without it the chain is still hash-linked, which detects partial edits
        inside the database, but it cannot be distinguished from a fully rewritten log.

        ``retired_addresses`` names policy signing addresses that are no longer in use but
        whose historical signatures must still verify after a rotation or compromise.
        """
        self._audit_signer = signer
        self._retired_audit_signers = tuple(address for address in retired_addresses if address)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """A connection for one unit of work, closed when the block ends.

        A sqlite3 connection used as a context manager commits or rolls back but stays open, so each
        call left a file descriptor to the garbage collector. The inner block keeps that commit and
        rollback; the finally closes it.
        """
        connection = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=15000")
            with connection:
                yield connection
        finally:
            connection.close()

    def _keep_private(self) -> None:
        """Only the owner of the database file may read it: it holds suppliers, amounts and sign-in names.

        An existing file is changed by its path. Opening and closing it here would drop the locks that this
        process's SQLite connections hold on it. SQLite gives new -wal and -shm files the rights of the database.
        """
        if str(self.path) == ":memory:":
            return
        if not self.path.exists():
            os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        for path in (self.path, Path(f"{self.path}-wal"), Path(f"{self.path}-shm")):
            # A file of another user stays as it is. That user decides who reads it.
            with contextlib.suppress(FileNotFoundError, PermissionError):
                if path.stat().st_mode & 0o077:
                    path.chmod(0o600)

    def initialize(self) -> None:
        self._keep_private()
        migrations = Path(__file__).resolve().parent / "migrations"
        if not migrations.exists():
            migrations = Path(__file__).resolve().parents[2] / "migrations"
        with self._connect() as connection:
            journal_mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(journal_mode).lower() != "wal":
                raise RuntimeError(f"SQLite WAL mode is required, got {journal_mode!r}")
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
                )
                for path in sorted(migrations.glob("*.sql")):
                    version = path.name
                    seen = connection.execute("SELECT 1 FROM schema_migrations WHERE version=?", (version,)).fetchone()
                    if seen:
                        continue
                    buffer = ""
                    for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
                        buffer += line
                        if sqlite3.complete_statement(buffer):
                            statement = buffer.strip()
                            if statement:
                                connection.execute(statement)
                            buffer = ""
                    if buffer.strip():
                        raise RuntimeError(f"Incomplete SQL migration: {version}")
                    connection.execute(
                        "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                        (version, utcnow().isoformat()),
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def bound_network(self) -> str | None:
        """The Arc network this database was bound to, or None before the first start."""
        with self._connect() as connection:
            row = connection.execute("SELECT value FROM deployment_settings WHERE key='arc_network'").fetchone()
        return row["value"] if row else None

    def bind_network(self, name: str, chain_id: int, label: str) -> None:
        """Record the network on first start; refuse a start on any other network afterwards."""
        self._network_guard(name, chain_id, label, record=True)

    def check_network(self, name: str, chain_id: int, label: str) -> None:
        """Refuse a database that belongs to another network, without recording a binding.

        For tools such as the anchor command, which must not decide a database's network by being
        run from a shell that happened to have ARC_NETWORK set.
        """
        self._network_guard(name, chain_id, label, record=False)

    def _network_guard(self, name: str, chain_id: int, label: str, *, record: bool) -> None:
        from .domain import ARC_NETWORKS, ARC_TESTNET

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute("SELECT value FROM deployment_settings WHERE key='arc_network'").fetchone()
                if row is not None:
                    bound = row["value"]
                elif self._has_records(connection):
                    # Unbound but used: the database predates the binding, and mainnet did not exist
                    # then, so its records were made on testnet. Approvals and decisions carry no
                    # chain id, and a testnet approval must never gate a mainnet payment.
                    bound = ARC_TESTNET.name
                else:
                    bound = None
                if bound is not None and bound != name:
                    bound_label = ARC_NETWORKS[bound].label if bound in ARC_NETWORKS else bound
                    raise NetworkMismatch(
                        f"This database belongs to {bound_label}, but ARC_NETWORK={name} ({label}). "
                        "Use a separate DATABASE_PATH for each Arc network."
                    )
                if record and row is None:
                    connection.execute(
                        "INSERT INTO deployment_settings(key,value,recorded_at) VALUES('arc_network',?,?)",
                        (name, utcnow().isoformat()),
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _has_records(connection: sqlite3.Connection) -> bool:
        return any(
            connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
            for table in ("invoices", "payments", "payment_attempts", "audit_events")
        )

    def deployment_secret(self, name: str) -> str:
        """A random value made on first use and kept, so a restart or a second process reads the same one."""
        with self._connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO deployment_settings(key,value,recorded_at) VALUES(?,?,?)",
                (name, secrets.token_hex(32), utcnow().isoformat()),
            )
            return str(connection.execute("SELECT value FROM deployment_settings WHERE key=?", (name,)).fetchone()[0])

    def get_deployment_setting(self, name: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute("SELECT value FROM deployment_settings WHERE key=?", (name,)).fetchone()
        return row["value"] if row else None

    def set_deployment_setting(self, name: str, value: str | None) -> None:
        """Keep a value for the next run of any process, or forget it."""
        with self._connect() as connection:
            if value is None:
                connection.execute("DELETE FROM deployment_settings WHERE key=?", (name,))
            else:
                connection.execute(
                    "INSERT INTO deployment_settings(key,value,recorded_at) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value,recorded_at=excluded.recorded_at",
                    (name, value, utcnow().isoformat()),
                )

    @staticmethod
    def _payments_stop(connection: sqlite3.Connection) -> dict | None:
        row = connection.execute("SELECT value FROM deployment_settings WHERE key='payments_stop'").fetchone()
        return json.loads(row["value"]) if row else None

    def in_use_since(self) -> datetime | None:
        """When this database was created."""
        with self._connect() as connection:
            row = connection.execute("SELECT MIN(applied_at) AS at FROM schema_migrations").fetchone()
        return datetime.fromisoformat(row["at"]) if row and row["at"] else None

    def contract_history(self, chain_id: int, contract: str) -> dict | None:
        """How far the payments of a contract were read from the blockchain, or None before the first time."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT from_block, through_block, through_time, caught_up FROM contract_history "
                "WHERE chain_id=? AND contract=?",
                (chain_id, contract.lower()),
            ).fetchone()
        return dict(row) if row else None

    def start_contract_history(self, chain_id: int, contract: str, from_block: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO contract_history(chain_id,contract,from_block,through_block) VALUES(?,?,?,?)",
                (chain_id, contract.lower(), from_block, from_block - 1),
            )

    def extend_contract_history(
        self, chain_id: int, contract: str, first: int, last: int, logs: list[dict[str, Any]]
    ) -> None:
        """Save what the blocks ``first`` to ``last`` contained, together with the fact that they were read."""
        contract = contract.lower()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.executemany(
                    "INSERT OR IGNORE INTO contract_payments"
                    "(chain_id,contract,transaction_hash,log_index,payment_id,log_json,found_at) VALUES(?,?,?,?,?,?,?)",
                    [
                        (
                            chain_id,
                            contract,
                            str(log.get("transactionHash") or "").lower(),
                            int(str(log.get("logIndex") or "0x0"), 16),
                            str((log.get("topics") or [])[1:2] and log["topics"][1]).lower(),
                            json.dumps(log),
                            utcnow().isoformat(),
                        )
                        for log in logs
                    ],
                )
                # Another process can be reading too. The range only grows where it has no gap.
                connection.execute(
                    "UPDATE contract_history SET through_block=? "
                    "WHERE chain_id=? AND contract=? AND through_block<? AND through_block>=?",
                    (last, chain_id, contract, last, first - 1),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def finish_contract_history(
        self, chain_id: int, contract: str, through_block: int, through_time: str | None, caught_up: bool
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE contract_history SET through_time=COALESCE(?, through_time), caught_up=? "
                "WHERE chain_id=? AND contract=? AND through_block=?",
                (through_time, int(caught_up), chain_id, contract.lower(), through_block),
            )

    def contract_logs(self, chain_id: int, contract: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT log_json FROM contract_payments WHERE chain_id=? AND contract=?", (chain_id, contract.lower())
            ).fetchall()
        return [json.loads(row["log_json"]) for row in rows]

    def unknown_contract_payments(self, chain_id: int, contract: str | None) -> list[dict[str, Any]]:
        """Payments the contract made that this database has no record of, not even as an earlier attempt."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT transaction_hash, payment_id, found_at FROM contract_payments "
                "WHERE chain_id=? AND contract=? AND payment_id NOT IN (SELECT lower(payment_id) FROM payments) "
                "AND payment_id NOT IN (SELECT lower(payment_id) FROM payment_attempts) ORDER BY found_at",
                (chain_id, (contract or "").lower()),
            ).fetchall()
        return [dict(row) for row in rows]

    def payments_stop(self) -> dict | None:
        """Who stopped all payments and when, or None while payments are allowed."""
        with self._connect() as connection:
            return self._payments_stop(connection)

    def stop_payments(self, actor: dict) -> int:
        """Stop all payments. Returns how many had already started and can still go through.

        `create_payment` reads the stop in the transaction that authorizes a payment, and the sender reads it
        again right before the money moves. A payment that got past both is one of those counted here.
        Stopping again takes back an agreement to start that still waits for a second person.
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._auth_assert_not_revoked(connection, actor.get("reviewer_identity") or {})
                stop = self._payments_stop(connection)
                started = connection.execute(
                    "SELECT COUNT(*) FROM payments WHERE state IN (?,?,?) "
                    "AND json_extract(record_json,'$.withheld_reason') IS NULL",
                    (
                        WorkflowState.AUTHORIZED.value,
                        WorkflowState.SUBMITTED.value,
                        WorkflowState.NEEDS_RECONCILIATION.value,
                    ),
                ).fetchone()[0]
                if stop is None or stop["start_agreed_by"]:
                    stop = {"stopped_at": utcnow().isoformat(), "stopped_by": actor, "start_agreed_by": []}
                    self._save_payments_stop(connection, stop)
                    self._append_event(
                        connection, None, "PAYMENTS_STOPPED", "STOPPED", {"by": actor, "already_started": started}
                    )
                connection.commit()
                return int(started)
            except Exception:
                connection.rollback()
                raise

    def allow_payments(
        self,
        actor: dict,
        *,
        needed: int,
        same_person: Callable[[dict, dict], bool],
        still_counts: Callable[[dict], bool],
    ) -> dict | None:
        """Take the stop back once `needed` different people agree. Returns the stop while it still stands.

        `still_counts` says whether an earlier agreement is from someone with the role for it. Whether that person
        was removed is checked here.
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._auth_assert_not_revoked(connection, actor.get("reviewer_identity") or {})
                stop = self._payments_stop(connection)
                if stop is not None:
                    agreed = []
                    for given in filter(still_counts, stop["start_agreed_by"]):
                        # Someone who lost access in the meantime does not count any more.
                        with contextlib.suppress(ReviewerRevoked):
                            self._auth_assert_not_revoked(connection, given.get("reviewer_identity") or {})
                            agreed.append(given)
                    if not any(same_person(given, actor) for given in agreed):
                        agreed.append(actor)
                    elif len(agreed) < needed:
                        raise SamePersonAgain("The same person cannot agree twice")
                    if len(agreed) >= needed:
                        connection.execute("DELETE FROM deployment_settings WHERE key='payments_stop'")
                        self._append_event(connection, None, "PAYMENTS_ALLOWED", "ALLOWED", {"by": agreed})
                        stop = None
                    else:
                        stop["start_agreed_by"] = agreed
                        self._save_payments_stop(connection, stop)
                        self._append_event(connection, None, "PAYMENTS_START_AGREED", "STOPPED", {"by": actor})
                connection.commit()
                return stop
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _save_payments_stop(connection: sqlite3.Connection, stop: dict) -> None:
        connection.execute(
            "INSERT INTO deployment_settings(key,value,recorded_at) VALUES('payments_stop',?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value,recorded_at=excluded.recorded_at",
            (canonical_json(stop), utcnow().isoformat()),
        )

    def health(self) -> bool:
        with self._connect() as connection:
            connection.execute("SELECT 1 FROM schema_migrations LIMIT 1").fetchone()
        return True

    def create_invoice(
        self, invoice: InvoiceRecord, idempotency_key: str, *, uploaded_by: dict | None = None
    ) -> tuple[InvoiceRecord, bool]:
        """Add an invoice once. `uploaded_by` is the signed-in person who sent it."""
        raw = invoice_to_dict(invoice)
        request_fingerprint = {key: value for key, value in raw.items() if key not in {"id", "created_at"}}
        request_hash = hashlib.sha256(canonical_json(request_fingerprint).encode()).hexdigest()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                previous = connection.execute(
                    "SELECT request_hash, resource_id FROM request_idempotency WHERE scope='create_invoice' AND idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if previous:
                    if previous["request_hash"] != request_hash:
                        raise ValueError("Idempotency-Key was already used with a different request")
                    record = connection.execute(
                        "SELECT data_json FROM invoices WHERE id=?", (previous["resource_id"],)
                    ).fetchone()
                    connection.commit()
                    return invoice_from_dict(json.loads(record["data_json"])), False

                existing = connection.execute(
                    "SELECT id, data_json FROM invoices WHERE supplier_id=? AND invoice_number=?",
                    (invoice.supplier_id, invoice.invoice_number),
                ).fetchone()
                if existing:
                    existing_data = json.loads(existing["data_json"])
                    existing_fingerprint = {
                        key: value for key, value in existing_data.items() if key not in {"id", "created_at"}
                    }
                    duplicate_same = (
                        hashlib.sha256(canonical_json(existing_fingerprint).encode()).hexdigest() == request_hash
                    )
                    if not duplicate_same:
                        raise ValueError("Supplier invoice number already exists with conflicting invoice data")
                    connection.execute(
                        "INSERT INTO request_idempotency(scope,idempotency_key,request_hash,resource_id,created_at) VALUES ('create_invoice',?,?,?,?)",
                        (idempotency_key, request_hash, existing["id"], utcnow().isoformat()),
                    )
                    connection.commit()
                    return invoice_from_dict(existing_data), False

                now = utcnow().isoformat()
                connection.execute(
                    "INSERT INTO invoices(id,supplier_id,invoice_number,data_json,state,updated_at) VALUES(?,?,?,?,?,?)",
                    (
                        invoice.id,
                        invoice.supplier_id,
                        invoice.invoice_number,
                        canonical_json(raw),
                        WorkflowState.RECEIVED.value,
                        now,
                    ),
                )
                connection.execute(
                    "INSERT INTO request_idempotency(scope,idempotency_key,request_hash,resource_id,created_at) VALUES ('create_invoice',?,?,?,?)",
                    (idempotency_key, request_hash, invoice.id, now),
                )
                self._append_event(
                    connection,
                    invoice.id,
                    "INVOICE_RECEIVED",
                    WorkflowState.RECEIVED.value,
                    {
                        "source_document_hash": invoice.source_document_hash,
                        **({"purchase_invoice_id": invoice.purchase_invoice_id} if invoice.purchase_invoice_id else {}),
                        **({"uploaded_by": uploaded_by} if uploaded_by else {}),
                    },
                )
                connection.commit()
                return invoice, True
            except Exception:
                connection.rollback()
                raise

    def invoices_by_source(self) -> dict[str, str]:
        """The invoice first created from each payable of the accounting system, by payable id.

        Taken from the audit events, because linking an invoice changes the payable and number on its record.
        """
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT invoice_id,json_extract(payload_json,'$.purchase_invoice_id') AS payable FROM audit_events "
                "WHERE event_type='INVOICE_RECEIVED' ORDER BY id DESC"
            ).fetchall()
        return {row["payable"]: row["invoice_id"] for row in rows if row["payable"]}

    def get_invoice(self, invoice_id: str) -> InvoiceRecord | None:
        with self._connect() as connection:
            row = connection.execute("SELECT data_json FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        return invoice_from_dict(json.loads(row["data_json"])) if row else None

    def list_invoices(self) -> list[tuple[InvoiceRecord, str]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT data_json,state FROM invoices ORDER BY updated_at DESC,id DESC"
            ).fetchall()
        return [(invoice_from_dict(json.loads(row["data_json"])), row["state"]) for row in rows]

    def invoices_with_payments(self) -> list[tuple[InvoiceRecord, str, dict | None]]:
        """Every invoice with its state and live payment, in list_invoices order, from one query."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT i.data_json,i.state,p.record_json FROM invoices i "
                "LEFT JOIN payments p ON p.invoice_id=i.id ORDER BY i.updated_at DESC,i.id DESC"
            ).fetchall()
        return [
            (
                invoice_from_dict(json.loads(row["data_json"])),
                row["state"],
                json.loads(row["record_json"]) if row["record_json"] else None,
            )
            for row in rows
        ]

    def invoice_page(self, limit: int, after: int | None = None) -> tuple[list[str], int | None, int]:
        """One page of invoice ids, newest first, and the position the next page starts after.

        Keyset paging on the table's rowid, which grows with each insert and never changes on update.
        updated_at would not do: every evaluation, approval or payment moves an invoice to the front,
        so an invoice that changed while someone paged would be skipped.
        """
        with self._connect() as connection:
            total = int(connection.execute("SELECT COUNT(*) FROM invoices").fetchone()[0])
            if after is None:
                rows = connection.execute(
                    "SELECT rowid AS position,id FROM invoices ORDER BY rowid DESC LIMIT ?", (limit + 1,)
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT rowid AS position,id FROM invoices WHERE rowid < ? ORDER BY rowid DESC LIMIT ?",
                    (after, limit + 1),
                ).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        next_after = int(rows[-1]["position"]) if more and rows else None
        return [row["id"] for row in rows], next_after, total

    def unevaluated_invoice_ids(self) -> list[str]:
        """Invoices with no recorded decision, whatever state a failed evaluation left them in.

        RECEIVED is included even with a decision, because an invoice put back there has to be
        evaluated again before anyone relies on the old one.
        """
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id FROM invoices WHERE decision_json IS NULL OR state='RECEIVED'"
            ).fetchall()
        return [row["id"] for row in rows]

    def list_supplier_invoices(self, supplier_id: str, invoice_number: str) -> list[InvoiceRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT data_json FROM invoices WHERE supplier_id=? AND invoice_number=?",
                (supplier_id, invoice_number),
            ).fetchall()
        return [invoice_from_dict(json.loads(row["data_json"])) for row in rows]

    def update_invoice_record(
        self,
        invoice: InvoiceRecord,
        event_type: str,
        payload: dict | None = None,
        *,
        unless_rejected: bool = False,
        unless_payment: bool = False,
    ) -> None:
        """Replace an invoice's stored data, keeping its state and appending an audit event.

        Used when linking a captured invoice to an ERPNext payable, where the payable fields
        become those of the accounting record. The decision is left stale on purpose so the
        caller must re-evaluate against the adopted evidence. `unless_rejected` refuses the write while a
        reviewer's rejection stands, so the invoice stays the one the reviewer judged. `unless_payment` refuses it
        while there is a payment that did not fail, so the invoice stays the one that was paid.
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if unless_rejected and self._rejection_stands(connection, invoice.id):
                    raise InvoiceMovedOn("A reviewer rejected the invoice")
                if (
                    unless_payment
                    and connection.execute(
                        "SELECT 1 FROM payments WHERE invoice_id=? AND state != ?",
                        (invoice.id, WorkflowState.FAILED.value),
                    ).fetchone()
                ):
                    raise InvoiceHasPayment("The invoice already has a payment")
                connection.execute(
                    "UPDATE invoices SET supplier_id=?, invoice_number=?, data_json=?, updated_at=? WHERE id=?",
                    (
                        invoice.supplier_id,
                        invoice.invoice_number,
                        canonical_json(invoice_to_dict(invoice)),
                        utcnow().isoformat(),
                        invoice.id,
                    ),
                )
                self._append_event(
                    connection,
                    invoice.id,
                    event_type,
                    self._state(connection, invoice.id),
                    payload or {},
                )
                connection.commit()
            except sqlite3.IntegrityError as exc:
                connection.rollback()
                raise DuplicateInvoiceNumber("another invoice already uses this supplier invoice number") from exc
            except Exception:
                connection.rollback()
                raise

    def find_invoice_by_number(self, supplier_id: str, invoice_number: str) -> InvoiceRecord | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT data_json FROM invoices WHERE supplier_id=? AND invoice_number=?",
                (supplier_id, invoice_number),
            ).fetchone()
        return invoice_from_dict(json.loads(row["data_json"])) if row else None

    def get_state(self, invoice_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute("SELECT state FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        return row["state"] if row else None

    def get_decision(self, invoice_id: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute("SELECT decision_json FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        return json.loads(row["decision_json"]) if row and row["decision_json"] else None

    def decisions_with_check(self, code: str) -> list[tuple[str, dict]]:
        """Every stored decision that recorded this check, whatever its result, oldest invoice first."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id,decision_json FROM invoices WHERE instr(decision_json, ?) > 0 ORDER BY rowid",
                (f'"{code}"',),
            ).fetchall()
        found = [(row["id"], json.loads(row["decision_json"])) for row in rows]
        return [
            (invoice_id, decision)
            for invoice_id, decision in found
            if any(check.get("code") == code for check in decision.get("policy_checks", []))
        ]

    def get_evidence_snapshot(self, invoice_id: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute("SELECT evidence_snapshot_json FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        return json.loads(row["evidence_snapshot_json"]) if row and row["evidence_snapshot_json"] else None

    def review_position(self, invoice_id: str) -> ReviewPosition:
        """The invoice's state, approvals and decision as stored, to hand back with a later write."""
        with self._connect() as connection:
            return self._review_position(connection, invoice_id)

    @staticmethod
    def _review_position(connection: sqlite3.Connection, invoice_id: str) -> ReviewPosition:
        row = connection.execute(
            "SELECT state,approval_json,decision_json FROM invoices WHERE id=?", (invoice_id,)
        ).fetchone()
        return ReviewPosition(*row) if row else ReviewPosition(None, None, None)

    def save_evaluation(
        self,
        invoice_id: str,
        decision: dict,
        state: str,
        evidence_snapshot: dict,
        *,
        unchanged_since: ReviewPosition | None = None,
        reopening: dict | None = None,
    ) -> None:
        """Store a decision. With `unchanged_since`, a review_position() read earlier, the write is refused
        if a person or another request has moved the invoice since. `reopening` is the review that takes a
        rejection back: it is stored with the decision or not at all. A paid invoice keeps the result it was
        paid on."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._assert_not_paid(connection, invoice_id)
                if unchanged_since is not None and self._review_position(connection, invoice_id) != unchanged_since:
                    raise InvoiceMovedOn("The invoice changed while it was being evaluated")
                if reopening is not None:
                    if not self._rejection_stands(connection, invoice_id):
                        raise InvoiceMovedOn("The rejection was taken back already")
                    payload = {"reviewer": reopening["reviewer"], "note": reopening["note"]}
                    if reopening.get("reviewer_identity"):
                        self._auth_assert_not_revoked(connection, reopening["reviewer_identity"])
                        payload["reviewer_identity"] = reopening["reviewer_identity"]
                    self._append_event(
                        connection, invoice_id, "HUMAN_REOPENED", self._state(connection, invoice_id), payload
                    )
                existing_payment = connection.execute(
                    "SELECT state FROM payments WHERE invoice_id=?", (invoice_id,)
                ).fetchone()
                effective_state = state
                if (
                    existing_payment
                    and state in DECISION_STATES
                    and existing_payment["state"] != WorkflowState.FAILED.value
                ):
                    # An authorization or settlement outranks a decision state. Without this,
                    # a concurrently re-evaluated invoice would report ELIGIBLE after its
                    # payment had already been confirmed and recorded in the ERP.
                    effective_state = existing_payment["state"]
                connection.execute(
                    "UPDATE invoices SET decision_json=?, evidence_snapshot_json=?, state=?, updated_at=? WHERE id=?",
                    (
                        canonical_json(decision),
                        canonical_json(evidence_snapshot),
                        effective_state,
                        utcnow().isoformat(),
                        invoice_id,
                    ),
                )
                self._append_event(
                    connection,
                    invoice_id,
                    "DECISION_RECORDED",
                    effective_state,
                    {
                        "action": decision["action"],
                        "evidence_hash": decision["evidence_hash"],
                        "policy_version": decision["policy_version"],
                        "checks": decision["policy_checks"],
                        "advisory": decision.get("advisory"),
                    },
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def set_state(
        self,
        invoice_id: str,
        state: str,
        event_type: str,
        payload: dict | None = None,
        *,
        unless_paid: bool = False,
    ) -> None:
        """Move an invoice to a state. `unless_paid` refuses that with InvoiceIsPaid once its payment is confirmed."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if unless_paid:
                    self._assert_not_paid(connection, invoice_id)
                connection.execute(
                    "UPDATE invoices SET state=?, updated_at=? WHERE id=?", (state, utcnow().isoformat(), invoice_id)
                )
                self._append_event(connection, invoice_id, event_type, state, payload or {})
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _auth_assert_not_revoked(connection, actor: dict) -> None:
        if connection.execute(
            "SELECT 1 FROM auth_revoked_subjects WHERE issuer=? AND subject=?",
            (actor.get("issuer"), actor.get("subject")),
        ).fetchone():
            raise ReviewerRevoked("Reviewer identity was revoked")

    @staticmethod
    def _assert_not_paid(connection: sqlite3.Connection, invoice_id: str) -> None:
        if connection.execute(
            "SELECT 1 FROM payments WHERE invoice_id=? AND state != ? "
            "AND json_extract(record_json,'$.confirmation_status') = 'CONFIRMED'",
            (invoice_id, WorkflowState.FAILED.value),
        ).fetchone():
            raise InvoiceIsPaid("The invoice is paid")

    def record_approval(
        self,
        invoice_id: str,
        approval: dict,
        *,
        rejected: dict | None = None,
        unchanged_since: ReviewPosition | None = None,
    ) -> None:
        """Append a review. `rejected` is the decision a rejection is about: it becomes the stored one, and
        the invoice is held, in the same transaction, so no stop in between leaves it payable. With
        `unchanged_since`, the position that decision was read at, a newer decision is never overwritten.
        A paid invoice takes no review any more."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._assert_not_paid(connection, invoice_id)
                if unchanged_since is not None and self._review_position(connection, invoice_id) != unchanged_since:
                    raise InvoiceMovedOn("The invoice changed while the review was being recorded")
                row = connection.execute("SELECT approval_json FROM invoices WHERE id=?", (invoice_id,)).fetchone()
                prior = json.loads(row["approval_json"]) if row and row["approval_json"] else []
                if approval.get("reviewer_identity"):
                    self._auth_assert_not_revoked(connection, approval["reviewer_identity"])
                prior.append(approval)
                connection.execute(
                    "UPDATE invoices SET approval_json=?, updated_at=? WHERE id=?",
                    (canonical_json(prior), utcnow().isoformat(), invoice_id),
                )
                payload = {
                    "reviewer": approval["reviewer"],
                    "approved": approval["approved"],
                    "acknowledged_checks": approval["acknowledged_checks"],
                }
                if approval.get("reviewer_identity"):
                    payload["reviewer_identity"] = approval["reviewer_identity"]
                self._append_event(
                    connection, invoice_id, "HUMAN_APPROVAL_RECORDED", self._state(connection, invoice_id), payload
                )
                if rejected is not None:
                    held = self._held_state(connection, invoice_id)
                    connection.execute(
                        "UPDATE invoices SET decision_json=?, state=? WHERE id=?",
                        (canonical_json(rejected), held, invoice_id),
                    )
                    self._append_event(
                        connection,
                        invoice_id,
                        "HUMAN_REJECTED",
                        held,
                        {
                            "reviewer": approval["reviewer"],
                            "action": rejected["action"],
                            "evidence_hash": rejected["evidence_hash"],
                        },
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _held_state(connection: sqlite3.Connection, invoice_id: str) -> str:
        """The state of a rejected invoice. A payment that can still settle keeps its own state on it, as it
        does for a decision, because that is what offers to reconcile the payment."""
        payment = connection.execute("SELECT state FROM payments WHERE invoice_id=?", (invoice_id,)).fetchone()
        if payment and payment["state"] != WorkflowState.FAILED.value:
            return payment["state"]
        return WorkflowState.HELD.value

    def restore_rejection(self, invoice_id: str) -> None:
        """Hold a rejected invoice again if an evaluation took its place in the state. Otherwise do nothing."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            checking = self._state(connection, invoice_id) == WorkflowState.EVIDENCE_CHECKING.value
            if not checking or not self._rejection_stands(connection, invoice_id):
                connection.rollback()
                return
            state = self._held_state(connection, invoice_id)
            connection.execute(
                "UPDATE invoices SET state=?, updated_at=? WHERE id=?", (state, utcnow().isoformat(), invoice_id)
            )
            self._append_event(connection, invoice_id, "REJECTION_KEPT", state, {})
            connection.commit()

    def rejection_stands(self, invoice_id: str) -> bool:
        """Whether a reviewer rejected this invoice, and nobody has reopened or approved it since.

        Read from the events, because the state cannot tell: a decision to hold leaves the same state as a
        rejection, and an evaluation that fails replaces it. A later decision ends it as well. None can be
        recorded over a rejection now, but before reopening existed that is how one was taken back.
        """
        with self._connect() as connection:
            return self._rejection_stands(connection, invoice_id)

    @staticmethod
    def _rejection_stands(connection: sqlite3.Connection, invoice_id: str) -> bool:
        invoice = connection.execute("SELECT approval_json FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        reviews = json.loads(invoice["approval_json"]) if invoice and invoice["approval_json"] else []
        if not reviews or reviews[-1].get("approved"):
            return False
        row = connection.execute(
            "SELECT event_type FROM audit_events WHERE invoice_id=? "
            "AND event_type IN ('HUMAN_REJECTED','HUMAN_REOPENED','DECISION_RECORDED') ORDER BY id DESC LIMIT 1",
            (invoice_id,),
        ).fetchone()
        return bool(row) and row["event_type"] == "HUMAN_REJECTED"

    def get_approval(self, invoice_id: str) -> list | None:
        with self._connect() as connection:
            row = connection.execute("SELECT approval_json FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        return json.loads(row["approval_json"]) if row and row["approval_json"] else None

    def record_identity_action(self, invoice_id: str, action: str, actor: dict) -> None:
        """Record verified intent, not a claim that the requested action succeeded."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute("SELECT state FROM invoices WHERE id=?", (invoice_id,)).fetchone()
                self._auth_assert_not_revoked(connection, actor)
                if row is not None:
                    self._append_event(
                        connection,
                        invoice_id,
                        "AUTHENTICATED_ACTION_REQUESTED",
                        row["state"],
                        {"action": action, "identity": actor},
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def auth_finish_login(self, state_hash: str, expires_at: int, now: int) -> bool:
        """Record a finished sign-in. False when it was finished before or came too late, so it works only once.

        Late ones are refused because a row is kept only until its sign-in expires. The table is older than
        this use: it used to hold sign-ins that were still waiting.
        """
        if expires_at <= now:
            return False
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("DELETE FROM auth_login_states WHERE expires_at<=?", (now,))
                added = connection.execute(
                    "INSERT OR IGNORE INTO auth_login_states(state_hash,nonce_hash,verifier,expires_at) VALUES (?,'','',?)",
                    (state_hash, expires_at),
                ).rowcount
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return added == 1

    def auth_login_finished(self, state_hash: str) -> bool:
        with self._connect() as connection:
            row = connection.execute("SELECT 1 FROM auth_login_states WHERE state_hash=?", (state_hash,)).fetchone()
        return row is not None

    def auth_subject_revoked(self, issuer: str, subject: str) -> bool:
        with self._connect() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM auth_revoked_subjects WHERE issuer=? AND subject=?", (issuer, subject)
                ).fetchone()
                is not None
            )

    def auth_create_session(
        self, session_hash: str, issuer: str, subject: str, authenticated_at: int, expires_at: int, now: int
    ) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("DELETE FROM auth_sessions WHERE expires_at<=?", (now,))
                if connection.execute(
                    "SELECT 1 FROM auth_revoked_subjects WHERE issuer=? AND subject=?", (issuer, subject)
                ).fetchone():
                    raise ValueError("Identity revoked")
                if connection.execute("SELECT COUNT(*) FROM auth_sessions").fetchone()[0] >= 10000:
                    raise RuntimeError("Too many sessions")
                per_subject = connection.execute(
                    "SELECT COUNT(*) FROM auth_sessions WHERE issuer=? AND subject=?", (issuer, subject)
                ).fetchone()[0]
                if per_subject >= MAX_SESSIONS_PER_SUBJECT:
                    # Evict the oldest rather than refusing the sign-in. Refusing would let anyone
                    # holding valid credentials for this subject lock it out of new sessions until
                    # one expired, which turns a safety valve into a denial of service.
                    connection.execute(
                        "DELETE FROM auth_sessions WHERE session_hash IN ("
                        "  SELECT session_hash FROM auth_sessions WHERE issuer=? AND subject=?"
                        "  ORDER BY authenticated_at ASC, session_hash ASC LIMIT ?)",
                        (issuer, subject, per_subject - MAX_SESSIONS_PER_SUBJECT + 1),
                    )
                connection.execute(
                    "INSERT INTO auth_sessions VALUES (?,?,?,?,?)",
                    (session_hash, issuer, subject, authenticated_at, expires_at),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def auth_get_session(self, session_hash: str, now: int) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT s.* FROM auth_sessions s LEFT JOIN auth_revoked_subjects r "
                "ON r.issuer=s.issuer AND r.subject=s.subject "
                "WHERE s.session_hash=? AND s.expires_at>? AND r.subject IS NULL",
                (session_hash, now),
            ).fetchone()
        return dict(row) if row else None

    def auth_delete_session(self, session_hash: str) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM auth_sessions WHERE session_hash=?", (session_hash,))

    def auth_revoke_subject(self, issuer: str, subject: str, actor: str, now: int) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "INSERT INTO auth_revoked_subjects VALUES (?,?,?,?) "
                    "ON CONFLICT(issuer,subject) DO UPDATE SET revoked_by=excluded.revoked_by,revoked_at=excluded.revoked_at",
                    (issuer, subject, actor, now),
                )
                connection.execute("DELETE FROM auth_sessions WHERE issuer=? AND subject=?", (issuer, subject))
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def payment_authorization_revision(self) -> int:
        """Monotonic authorization count: payments are retained even when settlement fails."""
        with self._connect() as connection:
            return self._authorization_count(connection)

    @staticmethod
    def _authorization_count(connection: sqlite3.Connection) -> int:
        # Archived attempts count too: replacing a failed attempt moves a row, and a count that
        # stayed level across a new authorization would let a stale balance check pass.
        return int(
            connection.execute(
                "SELECT (SELECT COUNT(*) FROM payments) + (SELECT COUNT(*) FROM payment_attempts)"
            ).fetchone()[0]
        )

    def payment_attempts(self, invoice_id: str) -> list[dict]:
        """Earlier attempts a new permit replaced, oldest first."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT record_json FROM payment_attempts WHERE invoice_id=? ORDER BY archived_at, payment_id",
                (invoice_id,),
            ).fetchall()
        return [json.loads(row["record_json"]) for row in rows]

    def due_failed_fees(self, invoice_id: str | None = None) -> list[dict]:
        """Failed transactions whose network fee is not in the books and is due for a try, of one invoice or of all.

        Each is kept when it is first seen here, because the payment can still turn out to be paid by another one.
        """
        now = utcnow().isoformat()
        with self._connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO failed_fee_bookings"
                "(transaction_hash,payment_id,invoice_id,payment_json,fee_units,status,next_attempt_at,updated_at) "
                "SELECT json_extract(record_json,'$.transaction_hash'),payment_id,invoice_id,record_json,"
                "json_extract(record_json,'$.fee_units'),'PENDING',?,? FROM ("
                "SELECT payment_id,invoice_id,record_json FROM payment_attempts UNION ALL "
                "SELECT payment_id,invoice_id,record_json FROM payments WHERE state='FAILED') "
                "WHERE json_extract(record_json,'$.transaction_hash') IS NOT NULL "
                "AND COALESCE(json_extract(record_json,'$.fee_units'),1)>0 AND (? IS NULL OR invoice_id=?)",
                (now, now, invoice_id, invoice_id),
            )
            rows = connection.execute(
                "SELECT * FROM failed_fee_bookings WHERE status!='RECORDED' AND next_attempt_at<=? "
                "AND (? IS NULL OR invoice_id=?) ORDER BY rowid",
                (now, invoice_id, invoice_id),
            ).fetchall()
        return [{**dict(row), "payment": json.loads(row["payment_json"])} for row in rows]

    def claim_failed_fee(self, transaction_hash: str, *, lease_seconds: int) -> bool:
        """Reserve the booking of this fee. False if it is booked, or another process is at it."""
        now = utcnow()
        with self._connect() as connection:
            claimed = connection.execute(
                "UPDATE failed_fee_bookings SET next_attempt_at=?, updated_at=? "
                "WHERE transaction_hash=? AND status!='RECORDED' AND next_attempt_at<=?",
                (
                    (now + timedelta(seconds=lease_seconds)).isoformat(),
                    now.isoformat(),
                    transaction_hash,
                    now.isoformat(),
                ),
            )
            return claimed.rowcount == 1

    def update_failed_fee(self, transaction_hash: str, updates: dict, event_type: str | None = None) -> None:
        """Store how the booking of a failed transaction's fee went, with an entry in the history if one is named."""
        columns = {**updates, "updated_at": utcnow().isoformat()}
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                f"UPDATE failed_fee_bookings SET {','.join(f'{name}=?' for name in columns)} WHERE transaction_hash=?",
                (*columns.values(), transaction_hash),
            )
            if event_type:
                row = connection.execute(
                    "SELECT * FROM failed_fee_bookings WHERE transaction_hash=?", (transaction_hash,)
                ).fetchone()
                names = ("transaction_hash", "payment_id", "fee_units", "entry_id", "error_code")
                self._append_event(
                    connection,
                    row["invoice_id"],
                    event_type,
                    self._state(connection, row["invoice_id"]),
                    {name: row[name] for name in names},
                )
            connection.commit()

    def learn_failed_fee(self, transaction_hash: str, fee_units: int) -> None:
        """Add a fee the provider named only later to the failed payment, so that every total counts it."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for table in ("payments", "payment_attempts"):
                connection.execute(
                    f"UPDATE {table} SET record_json=json_set(record_json,'$.fee_units',?) WHERE state='FAILED' "
                    "AND json_extract(record_json,'$.transaction_hash')=? "
                    "AND json_extract(record_json,'$.fee_units') IS NULL",
                    (fee_units, transaction_hash),
                )
            connection.execute(
                "UPDATE failed_fee_bookings SET fee_units=? WHERE transaction_hash=?", (fee_units, transaction_hash)
            )
            connection.commit()

    def failed_fee(self, payment: dict | None) -> dict | None:
        """The booking of the fee of this payment's transaction, if that transaction failed."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT status,entry_id,error_code FROM failed_fee_bookings WHERE transaction_hash=?",
                ((payment or {}).get("transaction_hash"),),
            ).fetchone()
        return dict(row) if row else None

    def create_payment(
        self,
        invoice_id: str,
        payment: dict,
        *,
        expected_revision: int | None = None,
        expected_invoice_hash: str | None = None,
        expected_approval: list | None = None,
        expected_reviewers: list[dict] | None = None,
        expected_requester: dict | None = None,
        expected_session_hash: str | None = None,
        replaces_failed_payment_id: str | None = None,
    ) -> tuple[dict, bool]:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    "SELECT payment_id,record_json,state FROM payments WHERE invoice_id=?", (invoice_id,)
                ).fetchone()
                if existing and not (
                    replaces_failed_payment_id
                    and existing["payment_id"] == replaces_failed_payment_id
                    and existing["state"] == WorkflowState.FAILED.value
                ):
                    connection.commit()
                    return json.loads(existing["record_json"]), False
                if self._payments_stop(connection) is not None:
                    raise PaymentsStopped("All payments are stopped")
                if expected_revision is not None:
                    # Compare inside the same writer transaction as authorization. Two invoices
                    # checked against the same balance cannot both obtain permits, even if the
                    # first settlement finishes before the second request reaches this write.
                    revision = self._authorization_count(connection)
                    if revision != expected_revision:
                        raise ValueError("Treasury authorizations changed during prepayment checks")
                    # A FAILED row is resolved whatever its status field says; releases before the
                    # status was kept in step with the state could leave UNCERTAIN on one.
                    pending = connection.execute(
                        "SELECT 1 FROM payments WHERE state != ? AND COALESCE(json_extract(record_json,'$.confirmation_status'),'') "
                        "NOT IN ('CONFIRMED','FAILED') LIMIT 1",
                        (WorkflowState.FAILED.value,),
                    ).fetchone()
                    if pending:
                        raise ValueError("Reconcile pending treasury authorizations before new spending")
                    current = connection.execute(
                        "SELECT state,decision_json,data_json,approval_json FROM invoices WHERE id=?", (invoice_id,)
                    ).fetchone()
                    decision = json.loads(current["decision_json"] or "{}") if current else {}
                    invoice_data = json.loads(current["data_json"]) if current else {}
                    invoice_data.pop("id", None)
                    invoice_data.pop("created_at", None)
                    current_hash = hashlib.sha256(canonical_json(invoice_data).encode()).hexdigest()
                    current_approval = (
                        json.loads(current["approval_json"]) if current and current["approval_json"] else None
                    )
                    if (
                        not current
                        or current["state"] != WorkflowState.ELIGIBLE.value
                        or current_hash != expected_invoice_hash
                        or current_approval != expected_approval
                        or decision.get("action") != "PAY_NOW"
                        or decision.get("evidence_hash") != payment["decision_evidence_hash"]
                    ):
                        raise ValueError("Invoice decision changed during prepayment checks")
                for actor in expected_reviewers or []:
                    self._auth_assert_not_revoked(connection, actor)
                if expected_requester:
                    self._auth_assert_not_revoked(connection, expected_requester)
                    session = connection.execute(
                        "SELECT 1 FROM auth_sessions WHERE session_hash=? AND issuer=? AND subject=? AND expires_at>?",
                        (
                            expected_session_hash,
                            expected_requester["issuer"],
                            expected_requester["subject"],
                            int(time.time()),
                        ),
                    ).fetchone()
                    if session is None:
                        raise ValueError("Requesting identity session ended before authorization")
                if existing:
                    # Only a FAILED row is archived. Its status field is set to match, because a row
                    # from an earlier release can still say UNCERTAIN and would read as unresolved.
                    archived = json.loads(existing["record_json"])
                    archived["confirmation_status"] = "FAILED"
                    connection.execute(
                        "INSERT INTO payment_attempts(payment_id,invoice_id,record_json,state,archived_at) VALUES(?,?,?,?,?)",
                        (
                            existing["payment_id"],
                            invoice_id,
                            canonical_json(archived),
                            existing["state"],
                            utcnow().isoformat(),
                        ),
                    )
                    connection.execute("DELETE FROM payments WHERE payment_id=?", (existing["payment_id"],))
                    self._append_event(
                        connection,
                        invoice_id,
                        "PAYMENT_ATTEMPT_ARCHIVED",
                        WorkflowState.FAILED.value,
                        {"payment_id": existing["payment_id"], "replaced_by": payment["payment_id"]},
                    )
                # The invoice can be linked to another bill later, and the payment belongs to this one.
                bill = connection.execute(
                    "SELECT json_extract(data_json,'$.purchase_invoice_id') FROM invoices WHERE id=?", (invoice_id,)
                ).fetchone()
                payment = {**payment, "purchase_invoice_id": bill[0] if bill else None}
                connection.execute(
                    "INSERT INTO payments(payment_id,invoice_id,idempotency_key,record_json,state,updated_at) VALUES(?,?,?,?,?,?)",
                    (
                        payment["payment_id"],
                        invoice_id,
                        payment["idempotency_key"],
                        canonical_json(payment),
                        payment["state"],
                        utcnow().isoformat(),
                    ),
                )
                connection.execute(
                    "UPDATE invoices SET state=?, updated_at=? WHERE id=?",
                    (WorkflowState.AUTHORIZED.value, utcnow().isoformat(), invoice_id),
                )
                self._append_event(
                    connection,
                    invoice_id,
                    "PAYMENT_AUTHORIZED",
                    WorkflowState.AUTHORIZED.value,
                    {
                        "payment_id": payment["payment_id"],
                        "permit_id": payment["permit"]["payment_id"],
                        "evidence_hash": payment["permit"]["evidence_hash"],
                        "authorized_by": payment.get("authorized_by"),
                    },
                )
                connection.commit()
                return payment, True
            except Exception:
                connection.rollback()
                raise

    def get_payment(self, invoice_id: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute("SELECT record_json FROM payments WHERE invoice_id=?", (invoice_id,)).fetchone()
        return json.loads(row["record_json"]) if row else None

    def payment_age_seconds(self, invoice_id: str) -> float | None:
        """Seconds since this invoice's payment record last changed, or None without one."""
        with self._connect() as connection:
            row = connection.execute("SELECT updated_at FROM payments WHERE invoice_id=?", (invoice_id,)).fetchone()
        if not row:
            return None
        updated = datetime.fromisoformat(row["updated_at"])
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        return (utcnow() - updated).total_seconds()

    def find_payment_by_operation(self, provider_transaction_id: str) -> tuple[str, dict] | None:
        """The invoice and payment the provider names as this operation, if one exists.

        The match is on the provider's own operation id, read from the stored record rather than a
        copied column so it sees whatever the provider layer last wrote. An empty id matches
        nothing, because a missing field must not select some other payment.
        """
        if not provider_transaction_id:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT invoice_id, record_json FROM payments "
                "WHERE json_extract(record_json,'$.provider_transaction_id')=? LIMIT 1",
                (provider_transaction_id,),
            ).fetchone()
            if row is None:
                # A replaced attempt keeps its operation id; a notification about it should still
                # name its invoice. Its state is FAILED, so the webhook records it as unmatched.
                row = connection.execute(
                    "SELECT invoice_id, record_json FROM payment_attempts "
                    "WHERE json_extract(record_json,'$.provider_transaction_id')=? ORDER BY archived_at DESC LIMIT 1",
                    (provider_transaction_id,),
                ).fetchone()
        return (row["invoice_id"], json.loads(row["record_json"])) if row else None

    def update_payment(
        self,
        invoice_id: str,
        updates: dict,
        state: str,
        event_type: str,
        payload: dict | None = None,
        *,
        expected_payment_id: str | None = None,
        unchanged_since: dict | None = None,
        reviewed_as: ReviewPosition | None = None,
        keep_settled: bool = False,
    ) -> None:
        """Merge `updates` into the invoice's payment. `unchanged_since` is the payment as the caller read
        it: the write is refused if another request has moved that payment on in the meantime. `reviewed_as`
        is a review_position() read earlier, and refuses the write if a reviewer has decided since. `keep_settled`
        refuses to confirm a confirmed payment again, or to take it back."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT payment_id,record_json FROM payments WHERE invoice_id=?", (invoice_id,)
                ).fetchone()
                if not row:
                    raise ValueError("Payment authorization does not exist")
                if expected_payment_id is not None and row["payment_id"] != expected_payment_id:
                    # Another request replaced the attempt this write was about.
                    raise PaymentAttemptChanged("The invoice's payment attempt changed before this update")
                record = json.loads(row["record_json"])
                if (
                    keep_settled
                    and record.get("state") in SETTLED_STATES
                    and (state not in SETTLED_STATES or event_type == "PAYMENT_CONFIRMED")
                ):
                    raise PaymentAlreadySettled("The payment is confirmed already")
                if unchanged_since is not None and payment_progress(record) != payment_progress(unchanged_since):
                    raise PaymentAttemptChanged("Another request moved this payment on before this update")
                if (
                    reviewed_as is not None
                    and self._review_position(connection, invoice_id).reviews != reviewed_as.reviews
                ):
                    raise PaymentAttemptChanged("A reviewer decided on the invoice before this update")
                record.update(updates)
                record["state"] = state
                connection.execute(
                    "UPDATE payments SET record_json=?, state=?, updated_at=? WHERE invoice_id=?",
                    (canonical_json(record), state, utcnow().isoformat(), invoice_id),
                )
                connection.execute(
                    "UPDATE invoices SET state=?, updated_at=? WHERE id=?", (state, utcnow().isoformat(), invoice_id)
                )
                self._append_event(connection, invoice_id, event_type, state, payload or {})
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def failed_payments_to_evaluate(self) -> list[str]:
        """Invoices whose withheld payment has closed, and that nothing has evaluated since."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT invoice_id,record_json FROM payments WHERE state='FAILED' ORDER BY rowid"
            ).fetchall()
        return [row["invoice_id"] for row in rows if json.loads(row["record_json"]).get("needs_evaluation")]

    def mark_payment_evaluated(self, invoice_id: str, payment_id: str) -> None:
        """Drop the marker above. It moves nothing, so it is no event and touches no state."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT record_json FROM payments WHERE invoice_id=? AND payment_id=?", (invoice_id, payment_id)
            ).fetchone()
            if row:
                record = {**json.loads(row["record_json"]), "needs_evaluation": False}
                connection.execute(
                    "UPDATE payments SET record_json=? WHERE invoice_id=? AND payment_id=?",
                    (canonical_json(record), invoice_id, payment_id),
                )
            connection.commit()

    def claim_circle_notification(
        self,
        notification_id: str,
        key_id: str,
        event_type: str,
        outcome: str,
        provider_transaction_id: str | None = None,
        invoice_id: str | None = None,
    ) -> bool:
        """Record one Circle notification id, returning False when it was already claimed.

        INSERT OR IGNORE on the primary key is the replay guard: two deliveries of the same id
        cannot both be processed, and a duplicate is a no-op success rather than an error. Only the
        notification row is written. The payment record is not touched here or anywhere else on
        this path.
        """
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO circle_notifications"
                    "(notification_id,key_id,event_type,provider_transaction_id,invoice_id,outcome,received_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        notification_id,
                        key_id,
                        event_type,
                        provider_transaction_id,
                        invoice_id,
                        outcome,
                        utcnow().isoformat(),
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return cursor.rowcount > 0

    def claim_erp_writeback(self, invoice_id: str, lease_seconds: int = 120) -> bool:
        now = utcnow()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT record_json,state FROM payments WHERE invoice_id=?", (invoice_id,)
                ).fetchone()
                if not row:
                    connection.rollback()
                    return False
                record = json.loads(row["record_json"])
                # A finished writeback is not re-claimable. An unfinished one is, even when the
                # payment entry already exists: the network-fee expense is a second document, and a
                # retry after that one failed must be allowed to finish the job. The state records
                # whether the writeback is finished, so that is what this checks.
                if (
                    row["state"] == WorkflowState.ERP_RECORDED.value
                    or record.get("state") == WorkflowState.ERP_RECORDED.value
                ):
                    connection.rollback()
                    return False
                claimed_at = record.get("erp_claimed_at")
                if claimed_at:
                    age = (now - datetime.fromisoformat(claimed_at)).total_seconds()
                    if age < lease_seconds:
                        connection.rollback()
                        return False
                record["erp_status"] = "WRITING"
                record["erp_claimed_at"] = now.isoformat()
                connection.execute(
                    "UPDATE payments SET record_json=?,state=?,updated_at=? WHERE invoice_id=?",
                    (canonical_json(record), WorkflowState.ERP_PENDING.value, now.isoformat(), invoice_id),
                )
                connection.execute(
                    "UPDATE invoices SET state=?,updated_at=? WHERE id=?",
                    (WorkflowState.ERP_PENDING.value, now.isoformat(), invoice_id),
                )
                self._append_event(connection, invoice_id, "ERP_WRITEBACK_CLAIMED", WorkflowState.ERP_PENDING.value, {})
                connection.commit()
                return True
            except Exception:
                connection.rollback()
                raise

    def events(self, invoice_id: str) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT event_type,state,payload_json,created_at,prev_hash,event_hash,signature,signer FROM audit_events WHERE invoice_id=? ORDER BY id",
                (invoice_id,),
            ).fetchall()
        return [
            {
                "type": row["event_type"],
                "state": row["state"],
                "payload": json.loads(row["payload_json"]),
                "created_at": row["created_at"],
                "prev_hash": row["prev_hash"],
                "event_hash": row["event_hash"],
                "signature": row["signature"],
                "signer": row["signer"],
            }
            for row in rows
        ]

    def verify_audit_chain(
        self,
        expected_signer: str | None = None,
        *,
        retired_signers: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Recompute the audit chain and report the first entry that does not check out.

        Detects an edited payload, a removed entry, a reordered chain and a rewritten tail. It cannot
        see that the newest entries were deleted; that needs a head recorded elsewhere (anchor.py).
        When entries were signed they are checked against the *configured* audit key, not
        against the signer recorded on the entry: an attacker who rewrites a log and records
        their own address as the signer must still fail. Without a configured key the hash
        chain is still verified, but the report says the signatures were not anchored.

        ``retired_signers`` exists for key rotation. An HSM key can be replaced but its
        historical signatures remain valid evidence, so a rotation may name the previous
        addresses it still accepts. Only addresses explicitly listed here are accepted:
        an unlisted key fails exactly as an attacker's would, so this widens nothing by
        default. It never accepts a signer recorded on the entry that was not listed.
        """
        current = expected_signer or (self._audit_signer.address if self._audit_signer is not None else None)
        retired = list(retired_signers) or list(getattr(self, "_retired_audit_signers", ()))
        accepted = {value.lower() for value in ([current] if current else []) + retired}
        expected = current
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT id,invoice_id,event_type,state,payload_json,created_at,prev_hash,event_hash,signature,signer "
                "FROM audit_events ORDER BY id"
            ).fetchall()

        expected_prev = GENESIS_HASH
        checked = 0
        signed = 0
        unanchored = 0
        unchained = 0

        def failure(reason: str, row_id: int) -> dict[str, Any]:
            return {
                "ok": False,
                "length": len(rows),
                "checked": checked,
                "signed": signed,
                "signature_anchor": "configured_signer" if expected else "not_configured",
                "unchained_prefix": unchained,
                "first_broken_id": row_id,
                "reason": reason,
            }

        for row in rows:
            if row["event_hash"] is None:
                if checked or accepted:
                    # The service has signed entries for as long as it has chained them. Skipping entries without
                    # a hash would let someone clear all hashes and start over.
                    return failure("entry_is_not_in_the_chain", row["id"])
                # Nothing to check against without a key: reported, never counted as verified.
                unchained += 1
                continue
            problem = self._chain_problem(row, expected_prev)
            if problem:
                return failure(problem, row["id"])
            if row["signature"]:
                signed += 1
                if not accepted:
                    # Nothing to check the signature against; say so rather than imply trust.
                    unanchored += 1
                else:
                    recovered = recover_digest_signer(bytes.fromhex(row["event_hash"][2:]), row["signature"])
                    if recovered is None or recovered.lower() not in accepted:
                        return failure("signature_is_not_from_the_configured_signer", row["id"])
                    if (row["signer"] or "").lower() not in accepted:
                        return failure("recorded_signer_is_not_the_configured_signer", row["id"])
            elif accepted:
                # Every entry is signed since the chain exists. Accepting one without a signature would let
                # someone edit it, recompute the hashes and drop the signatures they cannot make.
                return failure("signature_is_missing", row["id"])
            checked += 1
            expected_prev = row["event_hash"]
        return {
            "ok": True,
            "length": len(rows),
            "checked": checked,
            "signed": signed,
            "unanchored_signatures": unanchored,
            "signature_anchor": "configured_signer" if expected else "not_configured",
            "unchained_prefix": unchained,
            "head": expected_prev if checked else None,
            "reason": None,
        }

    def has_signed_entries(self) -> bool:
        with self._connect() as connection:
            row = connection.execute("SELECT 1 FROM audit_events WHERE signature IS NOT NULL LIMIT 1").fetchone()
        return row is not None

    def audit_head(self) -> str:
        with self._connect() as connection:
            row = connection.execute("SELECT event_hash FROM audit_events ORDER BY id DESC LIMIT 1").fetchone()
        return (row["event_hash"] if row and row["event_hash"] else GENESIS_HASH) or GENESIS_HASH

    @staticmethod
    def _chain_problem(row: Mapping[str, Any], expected_prev: str) -> str | None:
        if row["prev_hash"] != expected_prev:
            return "prev_hash_does_not_match_the_previous_entry"
        digest = _event_digest(
            {
                "invoice_id": row["invoice_id"],
                "event_type": row["event_type"],
                "state": row["state"],
                "payload_json": row["payload_json"],
                "created_at": row["created_at"],
                "prev_hash": row["prev_hash"],
            }
        )
        if "0x" + digest.hex() != row["event_hash"]:
            return "entry_contents_do_not_match_its_hash"
        return None

    def record_payment_plan(self, plan: dict, digest: str) -> str:
        """Persist advice before execution, with an audit-chain copy when it has an invoice."""
        plan_id = str(uuid.uuid4())
        entries = plan["ordered"] + plan["excluded"]
        invoice_id = entries[0]["invoice_id"] if entries else None
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "INSERT INTO payment_plans(id,created_at,invoice_id,digest,plan_json,status) VALUES (?,?,?,?,?,?)",
                    (plan_id, utcnow().isoformat(), invoice_id, digest, canonical_json(plan), "recorded"),
                )
                if invoice_id:
                    self._append_event(
                        connection,
                        invoice_id,
                        "PAYMENT_PLAN_RECORDED",
                        self._state(connection, invoice_id),
                        {"plan_id": plan_id, "digest": digest, "plan": plan},
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return plan_id

    def finish_payment_plan(self, plan_id: str, status: str, outcome: dict) -> None:
        """Close advice once. An outcome never changes invoice state or authorizes payment."""
        if status not in {"executed", "invalidated", "deferred", "failed", "empty"}:
            raise ValueError("Unknown payment plan outcome")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT invoice_id,status FROM payment_plans WHERE id=?", (plan_id,)
                ).fetchone()
                if row is None or row["status"] != "recorded":
                    raise ValueError("Only an open recorded payment plan can be finished")
                connection.execute(
                    "UPDATE payment_plans SET status=?,outcome_json=?,finished_at=? WHERE id=?",
                    (status, canonical_json(outcome), utcnow().isoformat(), plan_id),
                )
                if row["invoice_id"]:
                    self._append_event(
                        connection,
                        row["invoice_id"],
                        "PAYMENT_PLAN_FINISHED",
                        self._state(connection, row["invoice_id"]),
                        {"plan_id": plan_id, "status": status, "outcome": outcome},
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def payment_plan_history(self, limit: int = 20) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM payment_plans ORDER BY created_at DESC,id DESC LIMIT ?", (max(1, min(limit, 100)),)
            ).fetchall()
        return [
            {
                "id": row["id"],
                "created_at": row["created_at"],
                "finished_at": row["finished_at"],
                "digest": row["digest"],
                "plan": json.loads(row["plan_json"]),
                "status": row["status"],
                "outcome": json.loads(row["outcome_json"]),
            }
            for row in rows
        ]

    def open_case(self, invoice_id: str, fingerprint: str, items: list[dict], *, event: str | None = None) -> bool:
        """Insert a case for this invoice unless one already exists. Returns whether it was created.

        INSERT OR IGNORE on the primary key is what keeps two processes evaluating the same invoice
        at the same moment from opening two cases, and therefore from sending two alerts. The event is
        written with the case, so a process that stops cannot leave one that nobody is told about.
        """
        now = utcnow().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO exception_cases(invoice_id,status,fingerprint,opened_at,last_checked_at,updated_at) "
                    "VALUES(?,?,?,?,NULL,?)",
                    (invoice_id, "open", fingerprint, now, now),
                )
                created = cursor.rowcount > 0
                if created:
                    self._replace_case_items(connection, invoice_id, items)
                    self._add_case_event(connection, invoice_id, event)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return created

    def replace_case(
        self, invoice_id: str, status: str, fingerprint: str, items: list[dict], *, event: str | None = None
    ) -> None:
        """Rewrite a case's status, evidence fingerprint and items, and add its event, in one transaction.

        The stored draft is cleared here: it described the items being replaced, so keeping it
        would leave a note pointing at a check the case no longer fails.
        """
        now = utcnow().isoformat()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "UPDATE exception_cases SET status=?, fingerprint=?, draft_json=NULL, updated_at=? WHERE invoice_id=?",
                    (status, fingerprint, now, invoice_id),
                )
                self._replace_case_items(connection, invoice_id, items)
                self._add_case_event(connection, invoice_id, event)
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def set_case_draft(self, invoice_id: str, draft: dict | None) -> None:
        """Store the case's unsent draft note, or clear it with None. Advisory text only."""
        with self._connect() as connection:
            connection.execute(
                "UPDATE exception_cases SET draft_json=?, updated_at=? WHERE invoice_id=?",
                (canonical_json(draft) if draft is not None else None, utcnow().isoformat(), invoice_id),
            )

    @staticmethod
    def _replace_case_items(connection: sqlite3.Connection, invoice_id: str, items: list[dict]) -> None:
        connection.execute("DELETE FROM exception_case_items WHERE invoice_id=?", (invoice_id,))
        for position, item in enumerate(items):
            connection.execute(
                "INSERT INTO exception_case_items(invoice_id,position,check_code,detail,fix,source_type,source_id,owner_role) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    invoice_id,
                    position,
                    item["check_code"],
                    item["detail"],
                    item["fix"],
                    item["source_type"],
                    item.get("source_id"),
                    item["owner_role"],
                ),
            )

    def set_case_checked(self, invoice_id: str, checked_at: str | None = None) -> None:
        """Record that the worker re-read the evidence, whether or not it had changed."""
        now = utcnow().isoformat()
        with self._connect() as connection:
            connection.execute(
                "UPDATE exception_cases SET last_checked_at=?, updated_at=? WHERE invoice_id=?",
                (checked_at or now, now, invoice_id),
            )

    @staticmethod
    def _add_case_event(
        connection: sqlite3.Connection, invoice_id: str, event_type: str | None, detail: str | None = None
    ) -> None:
        if event_type is not None:
            connection.execute(
                "INSERT INTO exception_case_events(invoice_id,event_type,detail,created_at) VALUES(?,?,?,?)",
                (invoice_id, event_type, detail, utcnow().isoformat()),
            )

    def record_case_event(self, invoice_id: str, event_type: str, detail: str | None = None) -> None:
        with self._connect() as connection:
            self._add_case_event(connection, invoice_id, event_type, detail)

    def case_row(self, invoice_id: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT invoice_id,status,fingerprint,opened_at,last_checked_at,updated_at,draft_json "
                "FROM exception_cases WHERE invoice_id=?",
                (invoice_id,),
            ).fetchone()
        return dict(row) if row else None

    def open_case_rows(self) -> list[dict]:
        """Every case still open, oldest first, so a pass works through them in a stable order."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT invoice_id,status,fingerprint,opened_at,last_checked_at,updated_at FROM exception_cases "
                "WHERE status='open' ORDER BY opened_at, invoice_id",
            ).fetchall()
        return [dict(row) for row in rows]

    def cases_awaiting_alert(self) -> list[dict]:
        """Open cases whose latest opening has no alert attempt, so a repeat sends nothing.

        The comparison is against the newest `case_opened` rather than any alert event at all: a
        case that clears and then fails again is a new opening, and the operator is told about it
        again. So is a sanctions match nobody may accept, which turns the request into "do not pay". A case whose events were never written from the service still counts as unalerted.
        """
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT c.invoice_id,c.status,c.fingerprint,c.opened_at,c.last_checked_at,c.updated_at "
                "FROM exception_cases c WHERE c.status='open' AND COALESCE((SELECT MAX(id) FROM "
                "exception_case_events e WHERE e.invoice_id=c.invoice_id "
                "AND e.event_type IN ('case_opened','screening_match_blocks')),0) "
                ">= COALESCE((SELECT MAX(id) FROM exception_case_events e WHERE e.invoice_id=c.invoice_id "
                "AND e.event_type IN ('alert_sent','alert_failed')),0) ORDER BY c.opened_at, c.invoice_id",
            ).fetchall()
        return [dict(row) for row in rows]

    def case_items(self, invoice_id: str) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT check_code,detail,fix,source_type,source_id,owner_role FROM exception_case_items "
                "WHERE invoice_id=? ORDER BY position",
                (invoice_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def case_events(self, invoice_id: str) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT event_type,detail,created_at FROM exception_case_events WHERE invoice_id=? ORDER BY id",
                (invoice_id,),
            ).fetchall()
        return [{"type": row["event_type"], "detail": row["detail"], "at": row["created_at"]} for row in rows]

    def record_worker_run(self, started_at: str, finished_at: str, outcome: str, detail: dict) -> None:
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "INSERT INTO worker_runs(started_at, finished_at, outcome, detail_json) VALUES (?, ?, ?, ?)",
                    (started_at, finished_at, outcome, canonical_json(detail)),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def worker_summary(self, limit: int = 200) -> dict:
        """Recent passes, plus how many have failed in a row.

        Consecutive failures are what an alert watches: one degraded pass is noise, and ten in a row
        means the loop is not doing its job.
        """
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT started_at, finished_at, outcome, detail_json FROM worker_runs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        runs = [
            {
                "started_at": row["started_at"],
                "finished_at": row["finished_at"],
                "outcome": row["outcome"],
                "detail": json.loads(row["detail_json"]),
            }
            for row in rows
        ]
        consecutive_failures = 0
        for run in runs:
            if run["outcome"] == "ok":
                break
            consecutive_failures += 1
        outcomes: dict[str, int] = {}
        for run in runs:
            outcomes[run["outcome"]] = outcomes.get(run["outcome"], 0) + 1
        for failed in (runs[0]["detail"].get("alert_delivery") or []) if runs else []:
            # Runs from before the errors were shortened name the address of the webhook, which can hold a password.
            if "://" in str(failed.get("error")):
                failed["error"] = f"{str(failed['error']).split(':', 1)[0]}: not delivered"
        return {
            "last": runs[0] if runs else None,
            "consecutive_failures": consecutive_failures,
            "outcomes": outcomes,
            "observed": len(runs),
        }

    def record_screening(self, screening: dict) -> None:
        """Append one screening result. History is kept: a status change is a transition."""
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO screenings(supplier_id,wallet,status,tier,provider,dataset,response_hash,matches_json,reason,source,checked_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    screening["supplier_id"],
                    screening.get("wallet"),
                    screening["status"],
                    screening["tier"],
                    screening.get("provider"),
                    screening.get("dataset"),
                    screening.get("response_hash"),
                    canonical_json(screening.get("matches", [])),
                    screening.get("reason"),
                    screening["source"],
                    screening["checked_at"],
                ),
            )

    def latest_screening(self, supplier_id: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT supplier_id,wallet,status,tier,provider,dataset,response_hash,matches_json,reason,source,checked_at "
                "FROM screenings WHERE supplier_id=? ORDER BY id DESC LIMIT 1",
                (supplier_id,),
            ).fetchone()
        return _screening_row(row) if row else None

    def screenings(self, supplier_id: str) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT supplier_id,wallet,status,tier,provider,dataset,response_hash,matches_json,reason,source,checked_at "
                "FROM screenings WHERE supplier_id=? ORDER BY id",
                (supplier_id,),
            ).fetchall()
        return [_screening_row(row) for row in rows]

    def has_fixtures(self) -> bool:
        """Onboarding must not overwrite a partially configured local accounting fixture."""
        with self._connect() as connection:
            return connection.execute("SELECT 1 FROM fixtures LIMIT 1").fetchone() is not None

    def seed_fixture(self, kind: str, key: str, value: dict) -> None:
        self.seed_fixtures([(kind, key, value)])

    def seed_fixtures(self, records: list[tuple[str, str, dict]], *, actor: dict | None = None) -> None:
        """Write records of the simulated accounting system, all of them or none. Refused when the signed-in
        `actor` has lost access."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if actor is not None:
                    self._auth_assert_not_revoked(connection, actor)
                connection.executemany(
                    "INSERT INTO fixtures(kind,fixture_key,data_json) VALUES(?,?,?) ON CONFLICT(kind,fixture_key) DO UPDATE SET data_json=excluded.data_json",
                    [(kind, key, canonical_json(value)) for kind, key, value in records],
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def get_supplier_fixture(self, supplier_id: str) -> dict | None:
        return self._fixture("supplier", supplier_id)

    def get_order_fixtures(self, order_ids: tuple[str, ...]) -> list[dict]:
        return [value for item in order_ids if (value := self._fixture("purchase_order", item)) is not None]

    def get_receipt_fixtures(self, receipt_ids: tuple[str, ...]) -> list[dict]:
        return [value for item in receipt_ids if (value := self._fixture("receipt", item)) is not None]

    def _fixture(self, kind: str, key: str) -> dict | None:
        return self.get_fixture(kind, key)

    def get_fixture(self, kind: str, key: str) -> dict | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT data_json FROM fixtures WHERE kind=? AND fixture_key=?", (kind, key)
            ).fetchone()
        return json.loads(row["data_json"]) if row else None

    def list_fixtures(self, kind: str) -> list[dict]:
        """Every fixture of a kind, in insertion order.

        Discovery needs to enumerate what the simulated accounting system holds, which a lookup by
        key cannot do. Insertion order keeps a pass deterministic and repeatable.
        """
        with self._connect() as connection:
            rows = connection.execute("SELECT data_json FROM fixtures WHERE kind=? ORDER BY rowid", (kind,)).fetchall()
        return [json.loads(row["data_json"]) for row in rows]

    def record_receivable(self, receivable: dict) -> dict:
        """Insert or refresh one expected inflow, keyed by the accounting system's id.

        Re-ingestion must not duplicate a receipt the forecast already counts, so the
        external id is the identity and a re-import replaces the row.
        """
        row: dict[str, Any] = {
            "external_id": str(receivable["external_id"]),
            "customer": str(receivable.get("customer") or ""),
            "reference": str(receivable.get("reference") or receivable["external_id"]),
            "amount_units": int(receivable["amount_units"]),
            "currency": str(receivable.get("currency") or "USDC").upper(),
            "expected_date": str(receivable["expected_date"]),
            "source": str(receivable.get("source") or "erp"),
            "collected_at": receivable.get("collected_at"),
        }
        if row["amount_units"] <= 0:
            raise ValueError("a receivable must carry a positive amount")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    "INSERT INTO receivables(external_id,customer,reference,amount_units,currency,expected_date,source,collected_at,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(external_id) DO UPDATE SET customer=excluded.customer,reference=excluded.reference,"
                    "amount_units=excluded.amount_units,currency=excluded.currency,expected_date=excluded.expected_date,"
                    "source=excluded.source,collected_at=excluded.collected_at",
                    (
                        row["external_id"],
                        row["customer"],
                        row["reference"],
                        row["amount_units"],
                        row["currency"],
                        row["expected_date"],
                        row["source"],
                        row["collected_at"],
                        utcnow().isoformat(),
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return row

    def list_open_receivables(self) -> list[dict]:
        """Expected inflows not yet collected, in expected-date order."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT external_id,customer,reference,amount_units,currency,expected_date,source,collected_at "
                "FROM receivables WHERE collected_at IS NULL ORDER BY expected_date, external_id",
            ).fetchall()
        return [dict(row) for row in rows]

    def drop_open_receivables_except(self, external_ids: list[str]) -> int:
        """Forget open inflows the accounting system no longer reports, such as paid ones. Returns how many."""
        kept = set(external_ids)
        with self._connect() as connection:
            rows = connection.execute("SELECT external_id FROM receivables WHERE collected_at IS NULL").fetchall()
            gone = [(row["external_id"],) for row in rows if row["external_id"] not in kept]
            connection.executemany("DELETE FROM receivables WHERE external_id=? AND collected_at IS NULL", gone)
        return len(gone)

    def mark_receivable_collected(self, external_id: str, collected_at: str | None = None) -> bool:
        """Stop counting an inflow once the money has arrived. Returns whether it existed."""
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE receivables SET collected_at=? WHERE external_id=? AND collected_at IS NULL",
                (collected_at or utcnow().isoformat(), external_id),
            )
        return cursor.rowcount > 0

    @staticmethod
    def _state(connection: sqlite3.Connection, invoice_id: str) -> str:
        row = connection.execute("SELECT state FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        return row["state"] if row else WorkflowState.RECEIVED.value

    def _append_event(
        self, connection: sqlite3.Connection, invoice_id: str | None, event_type: str, state: str, payload: dict
    ) -> None:
        """Append one hash-linked entry. Must run inside the caller's BEGIN IMMEDIATE block.

        `invoice_id` is None for an entry about the whole deployment, such as stopping all payments.

        Reading the head and inserting in the same transaction is what keeps the chain from
        forking under concurrent writers.
        """
        created_at = utcnow().isoformat()
        previous = connection.execute("SELECT event_hash FROM audit_events ORDER BY id DESC LIMIT 1").fetchone()
        prev_hash = (previous["event_hash"] if previous and previous["event_hash"] else GENESIS_HASH) or GENESIS_HASH
        event = {
            "invoice_id": invoice_id,
            "event_type": event_type,
            "state": state,
            "payload_json": canonical_json(payload),
            "created_at": created_at,
            "prev_hash": prev_hash,
        }
        digest = _event_digest(event)
        event_hash = "0x" + digest.hex()
        signature = None
        signer = None
        if self._audit_signer is not None:
            signature = self._audit_signer.sign_digest(digest)
            signer = self._audit_signer.address
        connection.execute(
            "INSERT INTO audit_events(invoice_id,event_type,state,payload_json,created_at,prev_hash,event_hash,signature,signer) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (
                invoice_id,
                event_type,
                state,
                event["payload_json"],
                created_at,
                prev_hash,
                event_hash,
                signature,
                signer,
            ),
        )
