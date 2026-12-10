"""Shared event envelope, Redis Streams client, and Week 2 migration utilities."""

from events.envelope import (
    EventEnvelope,
    compute_payload_hash,
    parse_aware_utc,
    parse_decimal_str,
)
from events.migrations import (
    apply_week2_migrations,
    bootstrap_week2_accounts,
    ensure_test_database,
)
from events.streams import (
    CG_AGENT,
    CG_LEDGER,
    CG_LIMITS,
    CG_RISK,
    CG_SIM,
    PX_LAST_KEY,
    STREAM_APPROVALS,
    STREAM_BREACHES,
    STREAM_DLQ,
    STREAM_LEDGER_COMMITTED,
    STREAM_METRICS,
    STREAM_PRICES,
    STREAM_TRADES,
    STREAM_TRANSFERS,
    StreamClient,
    scoped_key,
)

__all__ = [
    "CG_AGENT",
    "CG_LEDGER",
    "CG_LIMITS",
    "CG_RISK",
    "CG_SIM",
    "EventEnvelope",
    "PX_LAST_KEY",
    "STREAM_APPROVALS",
    "STREAM_BREACHES",
    "STREAM_DLQ",
    "STREAM_LEDGER_COMMITTED",
    "STREAM_METRICS",
    "STREAM_PRICES",
    "STREAM_TRADES",
    "STREAM_TRANSFERS",
    "StreamClient",
    "apply_week2_migrations",
    "bootstrap_week2_accounts",
    "compute_payload_hash",
    "ensure_test_database",
    "parse_aware_utc",
    "parse_decimal_str",
    "scoped_key",
]
