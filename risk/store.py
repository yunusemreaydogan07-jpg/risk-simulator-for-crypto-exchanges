"""PostgreSQL persistence for risk-engine outputs: `price_snapshots` and `metric_snapshots`.

Single writer: `risk-engine` (SYSTEM_DESIGN §2.3, §2.9). Rows are written *before* the
corresponding `metrics` stream message (dual-write rule §2.1) and re-processing an epoch
is idempotent: `UNIQUE (run_id, as_of, kind)` with first-write-wins semantics.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from events.envelope import parse_aware_utc
from events.migrations import apply_week2_migrations
from valuation.models import PricePoint

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WEEK4_MIGRATION_PATH = REPO_ROOT / "migrations" / "0003_week4_risk_metrics.sql"


def apply_week4_migrations(dsn: str) -> None:
    """Idempotently apply Week 1/2 schema plus the Week 4 risk metric tables."""
    apply_week2_migrations(dsn)
    week4_sql = DEFAULT_WEEK4_MIGRATION_PATH.read_text(encoding="utf-8")
    with psycopg.connect(dsn) as conn:
        conn.execute(week4_sql)


def canonical(obj: Any) -> Any:
    """Recursively sort mapping keys so JSON serialization is byte-stable."""
    if isinstance(obj, Mapping):
        return {str(k): canonical(obj[k]) for k in sorted(obj, key=str)}
    if isinstance(obj, (list, tuple)):
        return [canonical(v) for v in obj]
    return obj


def canonical_json(obj: Any) -> str:
    return json.dumps(canonical(obj), separators=(",", ":"), ensure_ascii=False, sort_keys=True)


def content_hash(obj: Any) -> bytes:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).digest()


def price_vector(prices_used: Mapping[str, PricePoint]) -> dict[str, dict[str, Any]]:
    """Canonical full price vector of a snapshot (the content that is hashed)."""
    return {
        pair: {
            "price": str(pt.price),
            "event_time": pt.event_time.isoformat(),
            "seq": pt.seq,
            "source": pt.source,
            "is_derived": pt.is_derived,
        }
        for pair, pt in sorted(prices_used.items())
    }


@dataclass(frozen=True)
class MetricRow:
    """One metric family for one epoch, as persisted (or to be persisted)."""

    kind: str
    payload: dict[str, Any]
    stale_inputs: frozenset[str] = field(default_factory=frozenset)
    partial: bool = False

    @property
    def payload_hash(self) -> bytes:
        return content_hash(self.payload)


@dataclass(frozen=True)
class PersistResult:
    price_snapshot_id: int | None
    price_snapshot_hash: str | None
    rows: dict[str, MetricRow]
    inserted: tuple[str, ...]
    conflicts: tuple[str, ...] = ()


class MetricStore:
    """Writes price/metric snapshots to PostgreSQL in one transaction per epoch."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def ensure_schema(self) -> None:
        apply_week4_migrations(self.dsn)

    def persist_epoch(
        self,
        *,
        run_id: str,
        as_of: datetime,
        ledger_watermark: datetime | None,
        max_entry_id: int,
        prices: Mapping[str, Any] | None,
        rows: Mapping[str, MetricRow],
    ) -> PersistResult:
        """Insert the epoch's price snapshot and metric rows; return the persisted rows.

        Rows already present for `(run_id, as_of, kind)` are left untouched and their
        stored content is returned instead (first write wins), so a re-published
        `metrics` message always matches PostgreSQL.
        """
        target = parse_aware_utc(as_of, "as_of")
        persisted: dict[str, MetricRow] = {}
        inserted: list[str] = []
        conflicts: list[str] = []
        price_id: int | None = None
        price_hash_hex: str | None = None

        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                if prices:
                    digest = content_hash(prices)
                    price_hash_hex = digest.hex()
                    cur.execute(
                        """
                        INSERT INTO price_snapshots (content_hash, first_as_of, prices)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (content_hash) DO NOTHING
                        RETURNING id
                        """,
                        (digest, target, Jsonb(canonical(prices))),
                    )
                    row = cur.fetchone()
                    if row is None:
                        cur.execute(
                            "SELECT id FROM price_snapshots WHERE content_hash = %s",
                            (digest,),
                        )
                        row = cur.fetchone()
                    price_id = int(row[0]) if row is not None else None

                for kind in sorted(rows):
                    mrow = rows[kind]
                    cur.execute(
                        """
                        INSERT INTO metric_snapshots (
                            run_id, as_of, kind, ledger_watermark, max_entry_id,
                            price_snapshot_id, stale_inputs, partial, payload, payload_hash
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (run_id, as_of, kind) DO NOTHING
                        RETURNING id
                        """,
                        (
                            run_id,
                            target,
                            kind,
                            ledger_watermark,
                            int(max_entry_id),
                            price_id,
                            Jsonb(sorted(mrow.stale_inputs)),
                            mrow.partial,
                            Jsonb(canonical(mrow.payload)),
                            mrow.payload_hash,
                        ),
                    )
                    if cur.fetchone() is not None:
                        inserted.append(kind)
                        persisted[kind] = mrow
                        continue
                    cur.execute(
                        """
                        SELECT payload, payload_hash, stale_inputs, partial, price_snapshot_id
                        FROM metric_snapshots
                        WHERE run_id = %s AND as_of = %s AND kind = %s
                        """,
                        (run_id, target, kind),
                    )
                    stored = cur.fetchone()
                    if stored is None:  # pragma: no cover - concurrent delete
                        raise RuntimeError(f"metric_snapshots row vanished: {kind}@{target}")
                    if bytes(stored[1]) != mrow.payload_hash:
                        conflicts.append(kind)
                        logger.warning(
                            "metric_snapshots conflict run_id=%s as_of=%s kind=%s; "
                            "keeping first-written payload",
                            run_id,
                            target.isoformat(),
                            kind,
                        )
                    persisted[kind] = MetricRow(
                        kind=kind,
                        payload=dict(stored[0]),
                        stale_inputs=frozenset(stored[2] or []),
                        partial=bool(stored[3]),
                    )
                    if stored[4] is not None:
                        price_id = int(stored[4])

        return PersistResult(
            price_snapshot_id=price_id,
            price_snapshot_hash=price_hash_hex,
            rows=persisted,
            inserted=tuple(inserted),
            conflicts=tuple(conflicts),
        )

    def fetch_metric_rows(self, run_id: str, as_of: datetime | None = None) -> list[dict[str, Any]]:
        """Read back rows (ordered by as_of, kind) — used by tests and recovery."""
        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                if as_of is None:
                    cur.execute(
                        """
                        SELECT as_of, kind, ledger_watermark, max_entry_id, price_snapshot_id,
                               stale_inputs, partial, payload
                        FROM metric_snapshots WHERE run_id = %s ORDER BY as_of, kind
                        """,
                        (run_id,),
                    )
                else:
                    cur.execute(
                        """
                        SELECT as_of, kind, ledger_watermark, max_entry_id, price_snapshot_id,
                               stale_inputs, partial, payload
                        FROM metric_snapshots WHERE run_id = %s AND as_of = %s ORDER BY kind
                        """,
                        (run_id, parse_aware_utc(as_of, "as_of")),
                    )
                cols = [
                    "as_of",
                    "kind",
                    "ledger_watermark",
                    "max_entry_id",
                    "price_snapshot_id",
                    "stale_inputs",
                    "partial",
                    "payload",
                ]
                return [dict(zip(cols, r)) for r in cur.fetchall()]
