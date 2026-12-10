-- Week 7 AI agent notes (SYSTEM_DESIGN.md §2.2 agent-runner, §2.9 `agent_notes`;
-- FR-7.2/7.3/7.4, NFR-8, NFR-9; ADR-0007). Additive and idempotent.
--
-- Ownership: single writer `api` (POST /internal/notes, on behalf of agent-runner, which
-- has NO database connection). The LLM never writes here directly: agent-runner's own code
-- verifies the numbers and posts the note. Nothing in this table triggers any action.
--
-- Idempotency: UNIQUE (run_id, kind, subject_key). subject_key is derived by the api:
--   breach_note          -> 'breach:<breach_id>'   (one note per limit transition)
--   board_report         -> caller key, default as_of ISO-8601 (e.g. the week end)
--   scenario_suggestion  -> caller key, default as_of ISO-8601
-- A re-delivered `breaches` message therefore never produces a second note.
CREATE TABLE IF NOT EXISTS agent_notes (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('breach_note', 'board_report', 'scenario_suggestion')),
    subject_key TEXT NOT NULL,
    breach_id BIGINT NULL,              -- limit_breaches.id (plain value, no FK; NFR-8 ref)
    limit_id TEXT NULL,
    as_of TIMESTAMPTZ NOT NULL,         -- data instant the note is about (no look-ahead)
    ledger_watermark TIMESTAMPTZ NULL,
    max_entry_id BIGINT NOT NULL DEFAULT 0,
    price_snapshot_id BIGINT NULL,
    model TEXT NOT NULL,
    note_markdown TEXT NOT NULL,
    structured JSONB NOT NULL DEFAULT '{}'::jsonb,     -- e.g. {neden, etki, oneri[]}
    tool_calls JSONB NOT NULL DEFAULT '[]'::jsonb,     -- full tool call log of the run
    verification JSONB NOT NULL DEFAULT '{}'::jsonb,   -- {passed, checked_numbers, unmatched}
    verification_passed BOOLEAN NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1 CHECK (attempts >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (kind <> 'breach_note' OR (breach_id IS NOT NULL AND limit_id IS NOT NULL)),
    CHECK (verification_passed = COALESCE((verification ->> 'passed')::boolean, FALSE)),
    UNIQUE (run_id, kind, subject_key)
);

CREATE INDEX IF NOT EXISTS idx_agent_notes_kind_latest
    ON agent_notes (run_id, kind, as_of DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_agent_notes_breach
    ON agent_notes (run_id, breach_id);
