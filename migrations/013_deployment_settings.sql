-- Facts about the deployment that the database itself must remember. The first is which Arc
-- network its payments are signed for: a database holds one network's records, and starting it on
-- the other network is refused instead of reading testnet permits against mainnet or the reverse.
CREATE TABLE IF NOT EXISTS deployment_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
