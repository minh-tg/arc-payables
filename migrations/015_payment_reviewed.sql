-- The limits per supplier and per day count what went out without a reviewer. Payments from before those
-- limits do not say whether someone had accepted them, but their invoice does.
UPDATE payments SET record_json = json_set(record_json, '$.reviewed', json('true'))
WHERE json_type(record_json, '$.reviewed') IS NULL
  AND EXISTS (
    SELECT 1 FROM invoices
    WHERE invoices.id = payments.invoice_id
      AND json_valid(approval_json)
      AND json_type(approval_json) = 'array'
      AND json_extract(approval_json, '$[#-1].approved') = 1
  );
