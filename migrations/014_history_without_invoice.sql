-- Some entries of the signed history are about the whole deployment, such as stopping all payments, so an
-- entry no longer has to belong to an invoice. SQLite cannot drop NOT NULL from a column, so the table is
-- copied. Ids and contents stay as they are: every hash and signature still checks out.
CREATE TABLE audit_events_copy (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    invoice_id TEXT REFERENCES invoices(id),
    event_type TEXT NOT NULL,
    state TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    prev_hash TEXT,
    event_hash TEXT,
    signature TEXT,
    signer TEXT
);
INSERT INTO audit_events_copy(id,invoice_id,event_type,state,payload_json,created_at,prev_hash,event_hash,signature,signer)
SELECT id,invoice_id,event_type,state,payload_json,created_at,prev_hash,event_hash,signature,signer
FROM audit_events ORDER BY id;
DROP TABLE audit_events;
ALTER TABLE audit_events_copy RENAME TO audit_events;
CREATE INDEX idx_events_invoice_id_id ON audit_events(invoice_id, id);
