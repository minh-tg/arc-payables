-- Earlier payment attempts for an invoice. The payments table keeps one live attempt per invoice;
-- an attempt that failed definitely is moved here when a new permit replaces it, so the failure
-- stays in the settlement log and its fee stays counted. Rows are never updated or removed.
CREATE TABLE IF NOT EXISTS payment_attempts (
    payment_id TEXT PRIMARY KEY,
    invoice_id TEXT NOT NULL REFERENCES invoices(id),
    record_json TEXT NOT NULL,
    state TEXT NOT NULL,
    archived_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_payment_attempts_invoice ON payment_attempts(invoice_id, archived_at);
