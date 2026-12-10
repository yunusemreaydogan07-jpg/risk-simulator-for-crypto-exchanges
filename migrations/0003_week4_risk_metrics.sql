-- Week 4 risk-engine audit schema (SYSTEM_DESIGN.md §2.6, §2.9; NFR-5, NFR-8)
-- Additive and idempotent. Single writer: risk-engine.

-- Full price vector used by a metric, deduplicated by content hash (SHA-256 of the
-- canonical JSON of {pair: {price, event_time, seq, source, is_derived}}).
CREATE TABLE IF NOT EXISTS price_snapshots (
    id BIGSERIAL PRIMARY KEY,
    content_hash BYTEA NOT NULL UNIQUE,
    first_as_of TIMESTAMPTZ NOT NULL,
    prices JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- One row per (run, epoch, metric family). Re-processing an epoch is a no-op
-- (first write wins); `computed_at` is wall clock and for audit only.
CREATE TABLE IF NOT EXISTS metric_snapshots (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL,
    as_of TIMESTAMPTZ NOT NULL,
    kind TEXT NOT NULL,
    ledger_watermark TIMESTAMPTZ NULL,
    max_entry_id BIGINT NOT NULL DEFAULT 0,
    price_snapshot_id BIGINT NULL REFERENCES price_snapshots(id),
    stale_inputs JSONB NOT NULL DEFAULT '[]'::jsonb,
    partial BOOLEAN NOT NULL DEFAULT FALSE,
    payload JSONB NOT NULL,
    payload_hash BYTEA NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, as_of, kind)
);

CREATE INDEX IF NOT EXISTS idx_metric_snapshots_latest
    ON metric_snapshots (run_id, kind, as_of DESC);
