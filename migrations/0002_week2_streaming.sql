-- Week 2 streaming schema extensions (SYSTEM_DESIGN.md §2.9)
-- Additive and idempotent; Week 1 ledger/schema.sql remains untouched.

ALTER TABLE journal_entries
    ADD COLUMN IF NOT EXISTS payload_hash BYTEA;

ALTER TABLE accounts
    ADD COLUMN IF NOT EXISTS counterparty_ref TEXT NULL;

CREATE TABLE IF NOT EXISTS internal_transfers (
    correlation_id TEXT PRIMARY KEY,
    source_account_code TEXT NOT NULL REFERENCES accounts(code),
    dest_account_code TEXT NOT NULL REFERENCES accounts(code),
    in_transit_account_code TEXT NOT NULL REFERENCES accounts(code),
    counterparty_ref TEXT NULL,
    asset TEXT NOT NULL,
    amount NUMERIC(36, 18) NOT NULL CHECK (amount > 0),
    fee_amount NUMERIC(36, 18) NOT NULL DEFAULT 0 CHECK (fee_amount >= 0),
    status TEXT NOT NULL CHECK (status IN ('INITIATED', 'SETTLED', 'FAILED_REVERSED')),
    initiated_at TIMESTAMPTZ NOT NULL,
    expected_by TIMESTAMPTZ NOT NULL,
    settled_at TIMESTAMPTZ NULL,
    initiated_entry_id BIGINT NOT NULL REFERENCES journal_entries(id),
    final_entry_id BIGINT NULL REFERENCES journal_entries(id),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_internal_transfers_open_expected
    ON internal_transfers (expected_by)
    WHERE status = 'INITIATED';

CREATE TABLE IF NOT EXISTS ledger_watermarks (
    stream_scope TEXT PRIMARY KEY,
    batch_seq BIGINT NOT NULL DEFAULT 0,
    watermark TIMESTAMPTZ NOT NULL,
    transfers_barrier TIMESTAMPTZ NULL,
    trades_barrier TIMESTAMPTZ NULL,
    max_entry_id BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS price_ticks (
    id BIGSERIAL PRIMARY KEY,
    source TEXT NOT NULL,
    asset TEXT NOT NULL,
    quote_asset TEXT NOT NULL,
    event_time TIMESTAMPTZ NOT NULL,
    price NUMERIC(36, 18) NOT NULL CHECK (price > 0),
    sources JSONB NOT NULL DEFAULT '[]'::jsonb,
    is_derived BOOLEAN NOT NULL DEFAULT FALSE,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (source, asset, quote_asset, event_time)
);

CREATE INDEX IF NOT EXISTS idx_price_ticks_pair_time
    ON price_ticks (asset, quote_asset, event_time DESC);
