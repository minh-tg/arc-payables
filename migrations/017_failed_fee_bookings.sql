-- The network fee of a payment that failed on the blockchain, one row for each failed transaction, and whether it is
-- in the books yet. payment_json is the payment as it was when it failed. The payment itself can still move on.
CREATE TABLE IF NOT EXISTS failed_fee_bookings (
    transaction_hash TEXT PRIMARY KEY,
    payment_id TEXT NOT NULL,
    invoice_id TEXT NOT NULL REFERENCES invoices(id),
    payment_json TEXT NOT NULL,
    fee_units INTEGER,
    status TEXT NOT NULL,
    entry_id TEXT,
    error_code TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_failed_fee_bookings_payment ON failed_fee_bookings(payment_id);
