-- The invoice list is paged newest first by (updated_at, id). Without this index each page sorts
-- the whole table.
CREATE INDEX IF NOT EXISTS idx_invoices_updated_id ON invoices(updated_at DESC, id DESC);
