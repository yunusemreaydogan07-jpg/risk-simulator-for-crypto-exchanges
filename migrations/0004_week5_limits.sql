-- Week 5 limit-engine / action-engine schema (SYSTEM_DESIGN.md §2.2, §2.6, §2.9;
-- FR-6.2, FR-6.4; NFR-7, NFR-8, NFR-9; ADR-0004). Additive and idempotent.
--
-- Ownership (SYSTEM_DESIGN §2.2 PG table):
--   limit_breaches   : single writer limit-engine; api reads.
--   action_requests  : limit-engine writes the proposal and `status` (+ status_as_of,
--                      resolution_note); api writes ONLY the decision fields
--                      (decision, decided_by, decided_at, reason, decision_as_of).
-- No column of either table ever triggers money movement: an approved action only
-- records the human decision (ADR-0004).

-- One row per limit colour transition. Re-processing the same `metrics` message is a
-- no-op thanks to UNIQUE (run_id, limit_id, as_of). Snapshot references (NFR-8) are kept
-- as plain values (no FK) so metric tables can be pruned independently.
CREATE TABLE IF NOT EXISTS limit_breaches (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL,
    as_of TIMESTAMPTZ NOT NULL,
    limit_id TEXT NOT NULL,
    metric_kind TEXT NOT NULL,
    metric_path TEXT NOT NULL,
    value NUMERIC NULL,                 -- NULL only when the ratio is undefined (equity <= 0)
    threshold NUMERIC NULL,             -- boundary that was crossed (see ADR-0004)
    previous_state TEXT NOT NULL CHECK (previous_state IN ('GREEN', 'YELLOW', 'RED')),
    new_state TEXT NOT NULL CHECK (new_state IN ('GREEN', 'YELLOW', 'RED')),
    stale BOOLEAN NOT NULL DEFAULT FALSE,
    stale_inputs JSONB NOT NULL DEFAULT '[]'::jsonb,
    price_snapshot_id BIGINT NULL,
    ledger_watermark TIMESTAMPTZ NULL,
    max_entry_id BIGINT NOT NULL DEFAULT 0,
    metrics_event_id TEXT NOT NULL,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (previous_state <> new_state),
    UNIQUE (run_id, limit_id, as_of)
);

CREATE INDEX IF NOT EXISTS idx_limit_breaches_limit_latest
    ON limit_breaches (run_id, limit_id, as_of DESC);
CREATE INDEX IF NOT EXISTS idx_limit_breaches_as_of
    ON limit_breaches (run_id, as_of DESC);

-- Action proposals and their human decision (no separate approvals table, §2.9).
--   NOTIFIED          automatic alert, terminal on creation (no approval needed)
--   PENDING_APPROVAL  waits for a human decision (anything moving money / limiting customers)
--   MITIGATED         human approved; recorded only, executed (if at all) outside the system
--   REJECTED          human rejected
--   EXPIRED           limit improved below RED before any decision; closed undecided
CREATE TABLE IF NOT EXISTS action_requests (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL,
    breach_id BIGINT NOT NULL REFERENCES limit_breaches(id),
    limit_id TEXT NOT NULL,
    action_key TEXT NOT NULL,
    action_type TEXT NOT NULL CHECK (
        action_type IN ('alert', 'hedge_suggestion', 'withdrawal_slowdown', 'stop_new_transfers')
    ),
    requires_approval BOOLEAN NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('YELLOW', 'RED')),
    target TEXT NULL,
    message TEXT NOT NULL,
    owner TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('NOTIFIED', 'PENDING_APPROVAL', 'MITIGATED', 'REJECTED', 'EXPIRED')
    ),
    as_of TIMESTAMPTZ NOT NULL,
    price_snapshot_id BIGINT NULL,
    ledger_watermark TIMESTAMPTZ NULL,
    max_entry_id BIGINT NOT NULL DEFAULT 0,
    status_as_of TIMESTAMPTZ NOT NULL,  -- event time of the last status change
    resolution_note TEXT NULL,
    -- decision fields: written only by api (POST /actions/{id}/decision)
    decision TEXT NULL CHECK (decision IN ('approve', 'reject')),
    decided_by TEXT NULL,
    decided_at TIMESTAMPTZ NULL,
    reason TEXT NULL,
    decision_as_of TIMESTAMPTZ NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (breach_id, action_key),
    CHECK (requires_approval = (action_type <> 'alert')),
    CHECK (requires_approval OR status = 'NOTIFIED'),
    CHECK (NOT requires_approval OR status <> 'NOTIFIED'),
    CHECK (
        (decision IS NULL AND decided_by IS NULL AND decided_at IS NULL AND reason IS NULL)
        OR (decision IS NOT NULL AND decided_by IS NOT NULL AND decided_at IS NOT NULL
            AND reason IS NOT NULL AND length(btrim(reason)) > 0
            AND length(btrim(decided_by)) > 0)
    ),
    CHECK (decision IS NULL OR requires_approval),
    CHECK (status <> 'MITIGATED' OR decision IS NOT DISTINCT FROM 'approve'),
    CHECK (status <> 'REJECTED' OR decision IS NOT DISTINCT FROM 'reject'),
    CHECK (status <> 'EXPIRED' OR decision IS NULL)
);

CREATE INDEX IF NOT EXISTS idx_action_requests_status
    ON action_requests (run_id, status, id);
CREATE INDEX IF NOT EXISTS idx_action_requests_limit
    ON action_requests (run_id, limit_id, id DESC);
