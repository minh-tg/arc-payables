-- The network fee of a payment that failed after it reached the blockchain, and whether it is in the books yet.
-- The failed payment itself stays as it was recorded.
CREATE TABLE IF NOT EXISTS failed_fee_bookings (
    payment_id TEXT PRIMARY KEY,
    invoice_id TEXT NOT NULL REFERENCES invoices(id),
    status TEXT NOT NULL,
    entry_id TEXT,
    error_code TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    updated_at TEXT NOT NULL
);
