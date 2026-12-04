-- DemoBorsa double-entry exposure ledger schema
-- All posting amounts are recorded in native asset units (NUMERIC(36, 18))
-- and enforced to balance per asset at commit via a deferred constraint trigger.

CREATE TABLE IF NOT EXISTS accounts (
    id BIGSERIAL PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    account_type TEXT NOT NULL CHECK (account_type IN ('asset', 'liability', 'equity')),
    category TEXT NOT NULL,
    access_tier TEXT NOT NULL,
    is_counterparty BOOLEAN NOT NULL DEFAULT FALSE,
    description TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS journal_entries (
    id BIGSERIAL PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    entry_type TEXT NOT NULL,
    event_time TIMESTAMPTZ NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS postings (
    id BIGSERIAL PRIMARY KEY,
    journal_entry_id BIGINT NOT NULL REFERENCES journal_entries(id) ON DELETE CASCADE,
    account_id BIGINT NOT NULL REFERENCES accounts(id),
    asset TEXT NOT NULL,
    amount NUMERIC(36, 18) NOT NULL CHECK (amount <> 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_journal_entries_event_time
    ON journal_entries (event_time);

CREATE INDEX IF NOT EXISTS idx_postings_account_asset
    ON postings (account_id, asset);

CREATE INDEX IF NOT EXISTS idx_postings_entry_id
    ON postings (journal_entry_id);

CREATE OR REPLACE FUNCTION verify_journal_entry_balance()
RETURNS TRIGGER AS $$
DECLARE
    target_entry_id BIGINT;
    posting_count BIGINT;
BEGIN
    target_entry_id := COALESCE(NEW.journal_entry_id, OLD.journal_entry_id);

    IF NOT EXISTS (SELECT 1 FROM journal_entries WHERE id = target_entry_id) THEN
        RETURN NULL;
    END IF;

    SELECT COUNT(*) INTO posting_count
    FROM postings
    WHERE journal_entry_id = target_entry_id;

    IF posting_count < 2 THEN
        RAISE EXCEPTION 'Journal entry % must have at least 2 postings (got %)',
            target_entry_id, posting_count;
    END IF;

    IF EXISTS (
        SELECT 1
        FROM postings
        WHERE journal_entry_id = target_entry_id
        GROUP BY asset
        HAVING SUM(amount) <> 0
    ) THEN
        RAISE EXCEPTION 'Journal entry % is unbalanced for one or more assets',
            target_entry_id;
    END IF;

    IF TG_OP = 'UPDATE' AND OLD.journal_entry_id IS DISTINCT FROM NEW.journal_entry_id THEN
        IF EXISTS (SELECT 1 FROM journal_entries WHERE id = OLD.journal_entry_id) THEN
            SELECT COUNT(*) INTO posting_count
            FROM postings
            WHERE journal_entry_id = OLD.journal_entry_id;

            IF posting_count < 2 THEN
                RAISE EXCEPTION 'Journal entry % must have at least 2 postings (got %)',
                    OLD.journal_entry_id, posting_count;
            END IF;

            IF EXISTS (
                SELECT 1
                FROM postings
                WHERE journal_entry_id = OLD.journal_entry_id
                GROUP BY asset
                HAVING SUM(amount) <> 0
            ) THEN
                RAISE EXCEPTION 'Journal entry % is unbalanced for one or more assets',
                    OLD.journal_entry_id;
            END IF;
        END IF;
    END IF;

    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_verify_journal_entry_balance ON postings;

CREATE CONSTRAINT TRIGGER trg_verify_journal_entry_balance
AFTER INSERT OR UPDATE OR DELETE ON postings
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW
EXECUTE FUNCTION verify_journal_entry_balance();
