-- Every payment the contract reported, exactly as the node returned it. With these saved, a comparison only
-- has to read the blocks since the last one, and still covers the whole history.
CREATE TABLE IF NOT EXISTS contract_payments (
    chain_id INTEGER NOT NULL,
    contract TEXT NOT NULL,
    transaction_hash TEXT NOT NULL,
    log_index INTEGER NOT NULL,
    payment_id TEXT NOT NULL,
    log_json TEXT NOT NULL,
    found_at TEXT NOT NULL,
    PRIMARY KEY (chain_id, contract, transaction_hash, log_index)
);

-- How far the history of a contract was read without a gap, from the block the contract was created in.
CREATE TABLE IF NOT EXISTS contract_history (
    chain_id INTEGER NOT NULL,
    contract TEXT NOT NULL,
    from_block INTEGER NOT NULL,
    through_block INTEGER NOT NULL,
    through_time TEXT,
    caught_up INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chain_id, contract)
);
