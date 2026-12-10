"""Week 2 `ledger-writer`: Redis Streams → grouped PostgreSQL commits (SYSTEM_DESIGN.md §2.5).

Pipeline per batch (no SAVEPOINTs anywhere):

1. Read `transfers` + `trades` through consumer group `cg:ledger` (run_id-scoped keys).
2. Pre-validate in Python (envelope, mapping, ≥2 legs, per-asset Σ=0, Decimal, chart of
   accounts, late check, intra-batch idempotency dedup). Rejects go to `dlq(...)`.
3. One pooled connection / one transaction: bulk `INSERT … unnest … ON CONFLICT DO NOTHING
   RETURNING`, duplicate-vs-conflict resolution by `payload_hash`, `COPY postings`,
   `internal_transfers` state machine, `ledger_watermarks` upsert, `COMMIT`.
4. On unexpected failure: rollback and bisect; a single failing item → `dlq(poison)`.
5. Strict ordering: `COMMIT` → `XADD dlq` → `XADD ledger_committed` → `XACK`.

Watermark: `safe_watermark = min(last_barrier[s] for s in barrier_streams)` (both
`transfers` and `trades` by default). Until every barrier stream has delivered at least
one barrier the watermark stays at its initial value (earliest ledger event_time, i.e.
genesis). Barriers are `epoch_end` (replay) and `heartbeat` (live); both flush at once.

Late events: once the committed watermark has been closed by barriers on every barrier
stream, a data event with `event_time <= committed_watermark` goes to `dlq(late)`.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import socket
import sys
import time as _time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import psycopg
import redis
from psycopg_pool import ConnectionPool

from events.envelope import EventEnvelope
from events.streams import (
    CG_LEDGER,
    STREAM_LEDGER_COMMITTED,
    STREAM_TRADES,
    STREAM_TRANSFERS,
    DLQClass,
    StreamClient,
)
from ledger.exceptions import LedgerError
from ledger.mapper import (
    AccountMeta,
    EventMapper,
    LocationsConfig,
    MappedEntry,
    TransferOp,
    ValidationError,
    validate_entry_spec,
)

logger = logging.getLogger("ledger.writer")

DEFAULT_DSN = "postgresql://risk:riskpass@localhost:5432/demoborsa_risk"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"

CONTROL_EPOCH_END = "epoch_end"
CONTROL_HEARTBEAT = "heartbeat"
CONTROL_EVENT_TYPES: frozenset[str] = frozenset({CONTROL_EPOCH_END, CONTROL_HEARTBEAT})

LEDGER_STREAMS: tuple[str, str] = (STREAM_TRANSFERS, STREAM_TRADES)
_BARRIER_COLUMNS = {STREAM_TRANSFERS: "transfers_barrier", STREAM_TRADES: "trades_barrier"}
_EPOCH_ZERO = datetime(1970, 1, 1, tzinfo=timezone.utc)
_ZERO = Decimal("0")

PreCommitHook = Callable[[Sequence["BatchItem"]], None]


class TransferStateError(LedgerError):
    """Raised inside a commit when an `internal_transfers` transition is impossible."""


# --------------------------------------------------------------------------------------
# Public dataclasses
# --------------------------------------------------------------------------------------


@dataclass
class WriterConfig:
    """Tunables for the ledger-writer (defaults follow SYSTEM_DESIGN.md §2.5 / §2.7)."""

    batch_size: int = 500
    flush_interval_ms: int = 200
    block_ms: int = 200
    autoclaim_idle_ms: int = 30_000
    autoclaim_interval_ms: int = 5_000
    autoclaim_count: int = 500
    max_deliveries: int = 5
    barrier_streams: tuple[str, ...] = LEDGER_STREAMS
    trim_groups: tuple[str, ...] = (CG_LEDGER,)
    trim_every_batches: int = 50
    pool_min_size: int = 1
    pool_max_size: int = 4


@dataclass
class BatchItem:
    """A pre-validated data event waiting to be committed."""

    stream: str
    msg_id: str
    mapped: MappedEntry
    delivery_count: int = 1

    @property
    def idempotency_key(self) -> str:
        return self.mapped.idempotency_key


@dataclass
class DlqItem:
    """A message routed to the DLQ (published after COMMIT, before XACK)."""

    stream: str
    msg_id: str
    dlq_class: DLQClass
    error: str
    original: EventEnvelope | Mapping[str, Any]
    delivery_count: int = 1


@dataclass
class CommitResult:
    """Outcome of committing (possibly via bisect) the data items of one batch."""

    committed: list[BatchItem] = field(default_factory=list)
    duplicates: list[BatchItem] = field(default_factory=list)
    conflicts: list[tuple[BatchItem, str]] = field(default_factory=list)
    poison: list[tuple[BatchItem, str]] = field(default_factory=list)
    entry_ids: dict[str, int] = field(default_factory=dict)
    deltas: dict[tuple[str, str], Decimal] = field(default_factory=dict)
    bisected: bool = False

    def merge(self, other: CommitResult) -> None:
        self.committed.extend(other.committed)
        self.duplicates.extend(other.duplicates)
        self.conflicts.extend(other.conflicts)
        self.poison.extend(other.poison)
        self.entry_ids.update(other.entry_ids)
        for key, amount in other.deltas.items():
            self.deltas[key] = self.deltas.get(key, _ZERO) + amount
        self.bisected = self.bisected or other.bisected

    @property
    def max_entry_id(self) -> int:
        return max(self.entry_ids.values(), default=0)


@dataclass
class BatchReport:
    """Summary of a flushed batch; mirrors the `ledger_committed` payload."""

    batch_seq: int
    prev_watermark: datetime
    watermark: datetime
    committed: int
    duplicates: int
    dlq: int
    dlq_by_class: dict[str, int]
    max_entry_id: int
    stream_ids: dict[str, str]
    deltas: list[dict[str, str]]
    transfers_barrier: datetime | None
    trades_barrier: datetime | None
    entry_ids: dict[str, int]
    acked: int
    bisected: bool
    ledger_committed_id: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "batch_seq": self.batch_seq,
            "prev_watermark": _iso(self.prev_watermark),
            "watermark": _iso(self.watermark),
            "committed": self.committed,
            "duplicates": self.duplicates,
            "dlq": self.dlq,
            "dlq_by_class": dict(self.dlq_by_class),
            "max_entry_id": self.max_entry_id,
            "stream_ids": dict(self.stream_ids),
            "deltas": list(self.deltas),
            "transfers_barrier": _iso(self.transfers_barrier),
            "trades_barrier": _iso(self.trades_barrier),
        }


@dataclass
class _WatermarkState:
    batch_seq: int
    watermark: datetime
    barriers: dict[str, datetime | None]
    max_entry_id: int


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _dec_str(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "0") else text


def _canonical(postings: Iterable[tuple[str, str, Decimal]]) -> list[tuple[str, str, Decimal]]:
    return sorted((a.strip(), s.strip().upper(), amt.normalize()) for a, s, amt in postings)


def _parse_stream_id(stream_id: str) -> tuple[int, int]:
    ms, _, seq = stream_id.partition("-")
    return int(ms), int(seq or 0)


# --------------------------------------------------------------------------------------
# Writer
# --------------------------------------------------------------------------------------


class LedgerWriter:
    """Consumer-group driven, bisecting, grouped-commit ledger writer."""

    def __init__(
        self,
        dsn: str,
        redis_client: redis.Redis[Any],
        *,
        run_id: str = "live",
        consumer_name: str | None = None,
        config: WriterConfig | None = None,
        locations: LocationsConfig | None = None,
        mapper_factory: Callable[[Mapping[str, AccountMeta], LocationsConfig], Any] | None = None,
        pre_commit_hook: PreCommitHook | None = None,
        initial_watermark: datetime | None = None,
        pool: ConnectionPool | None = None,
    ) -> None:
        self.dsn = dsn
        self.config = config or WriterConfig()
        self.streams = StreamClient(redis_client, run_id=run_id)
        self.run_id = self.streams.run_id
        self.stream_scope = self.run_id
        self.group = CG_LEDGER
        self.consumer_name = consumer_name or f"ledger-writer-{socket.gethostname()}-{os.getpid()}"
        self.locations = locations if locations is not None else LocationsConfig.from_yaml()
        self._mapper_factory = mapper_factory or EventMapper
        self.pre_commit_hook = pre_commit_hook
        self._initial_watermark = initial_watermark
        self._owns_pool = pool is None
        self.pool = pool or ConnectionPool(
            dsn,
            min_size=self.config.pool_min_size,
            max_size=self.config.pool_max_size,
            open=True,
        )

        self.accounts: dict[str, AccountMeta] = {}
        self.mapper: Any = None
        self.has_late_events = False
        self._state: _WatermarkState
        self._last_stream_ids: dict[str, str] = {}
        self._recovered_own_pending = False
        self._last_autoclaim_at = 0
        self._batches_since_trim = 0
        self._read_count = 0
        self._stop = False
        self._reset_buffer()

        self.refresh_accounts()
        self._state = self._load_watermark_state()
        for stream in LEDGER_STREAMS:
            self.streams.ensure_group(stream, self.group, start_id="0")

    # -- lifecycle -------------------------------------------------------------------

    def close(self) -> None:
        if self._owns_pool:
            self.pool.close()

    def __enter__(self) -> LedgerWriter:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def stop(self) -> None:
        self._stop = True

    # -- state -----------------------------------------------------------------------

    def refresh_accounts(self) -> None:
        """(Re)load the chart of accounts into RAM and rebuild the mapper."""
        with self.pool.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, code, account_type, category, is_counterparty, counterparty_ref
                FROM accounts
                """
            ).fetchall()
        self.accounts = {
            str(r[1]): AccountMeta(
                id=int(r[0]),
                code=str(r[1]),
                account_type=str(r[2]),
                category=str(r[3]),
                is_counterparty=bool(r[4]),
                counterparty_ref=r[5],
            )
            for r in rows
        }
        self.mapper = self._mapper_factory(self.accounts, self.locations)

    def _load_watermark_state(self) -> _WatermarkState:
        with self.pool.connection() as conn:
            row = conn.execute(
                """
                SELECT batch_seq, watermark, transfers_barrier, trades_barrier, max_entry_id
                FROM ledger_watermarks WHERE stream_scope = %s
                """,
                (self.stream_scope,),
            ).fetchone()
            if row is not None:
                return _WatermarkState(
                    batch_seq=int(row[0]),
                    watermark=row[1],
                    barriers={STREAM_TRANSFERS: row[2], STREAM_TRADES: row[3]},
                    max_entry_id=int(row[4]),
                )
            initial = self._initial_watermark
            if initial is None:
                found = conn.execute("SELECT MIN(event_time) FROM journal_entries").fetchone()
                initial = found[0] if found and found[0] is not None else _EPOCH_ZERO
            max_id_row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM journal_entries").fetchone()
        return _WatermarkState(
            batch_seq=0,
            watermark=initial,
            barriers={STREAM_TRANSFERS: None, STREAM_TRADES: None},
            max_entry_id=int(max_id_row[0]) if max_id_row else 0,
        )

    @property
    def batch_seq(self) -> int:
        return self._state.batch_seq

    @property
    def committed_watermark(self) -> datetime:
        return self._state.watermark

    @property
    def barriers(self) -> dict[str, datetime | None]:
        return dict(self._state.barriers)

    @property
    def watermark_closed(self) -> bool:
        """True once every barrier stream has closed at least one epoch."""
        return all(self._state.barriers.get(s) is not None for s in self.config.barrier_streams)

    def _safe_watermark(self, barriers: Mapping[str, datetime | None]) -> datetime | None:
        values = [barriers.get(s) for s in self.config.barrier_streams]
        if not values or any(v is None for v in values):
            return None
        return min(v for v in values if v is not None)

    # -- buffer ----------------------------------------------------------------------

    def _reset_buffer(self) -> None:
        self._items: list[BatchItem] = []
        self._dlq: list[DlqItem] = []
        self._acks: list[tuple[str, str]] = []
        self._pending_barriers: dict[str, datetime] = {}
        self._batch_stream_ids: dict[str, str] = {}
        self._buffer_started_at: int | None = None

    @property
    def buffered(self) -> int:
        return len(self._acks)

    def _track(self, stream: str, msg_id: str) -> None:
        self._acks.append((stream, msg_id))
        prev = self._batch_stream_ids.get(stream)
        if prev is None or _parse_stream_id(msg_id) > _parse_stream_id(prev):
            self._batch_stream_ids[stream] = msg_id
        if self._buffer_started_at is None:
            self._buffer_started_at = _time.monotonic_ns()

    def _reject(
        self,
        stream: str,
        msg_id: str,
        dlq_class: DLQClass,
        error: str,
        original: EventEnvelope | Mapping[str, Any],
        delivery_count: int,
    ) -> None:
        self._dlq.append(DlqItem(stream, msg_id, dlq_class, error, original, delivery_count))
        logger.warning("dlq(%s) %s/%s: %s", dlq_class, stream, msg_id, error)

    def ingest(
        self,
        stream: str,
        msg_id: str,
        fields: Mapping[str, str],
        delivery_count: int = 1,
    ) -> BatchReport | None:
        """Buffer one raw stream message; returns a report if it triggered a flush."""
        self._track(stream, msg_id)

        if delivery_count > self.config.max_deliveries:
            self._reject(
                stream,
                msg_id,
                "poison",
                f"delivery_count {delivery_count} exceeds max_deliveries "
                f"{self.config.max_deliveries}",
                fields,
                delivery_count,
            )
            return self._maybe_flush_full()

        try:
            envelope = EventEnvelope.from_redis_fields(fields)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            self._reject(stream, msg_id, "validation", f"envelope: {exc}", fields, delivery_count)
            return self._maybe_flush_full()

        if envelope.run_id != self.run_id:
            self._reject(
                stream,
                msg_id,
                "validation",
                f"run_id mismatch: event {envelope.run_id!r} != writer {self.run_id!r}",
                envelope,
                delivery_count,
            )
            return self._maybe_flush_full()

        if envelope.event_type in CONTROL_EVENT_TYPES:
            if stream in _BARRIER_COLUMNS:
                current = self._pending_barriers.get(stream) or self._state.barriers.get(stream)
                if current is None or envelope.event_time > current:
                    self._pending_barriers[stream] = envelope.event_time
            return self.flush_batch()

        if self.watermark_closed and envelope.event_time <= self._state.watermark:
            self.has_late_events = True
            self._reject(
                stream,
                msg_id,
                "late",
                f"event_time {_iso(envelope.event_time)} <= committed watermark "
                f"{_iso(self._state.watermark)}",
                envelope,
                delivery_count,
            )
            return self._maybe_flush_full()

        try:
            mapped = self.mapper.map(envelope)
            # Defensive re-check: also guards custom/injected mappers.
            validate_entry_spec(mapped.spec, self.accounts)
        except (ValidationError, LedgerError, ValueError, TypeError) as exc:
            self._reject(stream, msg_id, "validation", str(exc), envelope, delivery_count)
            return self._maybe_flush_full()

        self._items.append(BatchItem(stream, msg_id, mapped, delivery_count))
        return self._maybe_flush_full()

    def _maybe_flush_full(self) -> BatchReport | None:
        if len(self._acks) >= self.config.batch_size:
            return self.flush_batch()
        return None

    def _flush_due(self) -> bool:
        if self._buffer_started_at is None:
            return False
        elapsed_ms = (_time.monotonic_ns() - self._buffer_started_at) // 1_000_000
        return elapsed_ms >= self.config.flush_interval_ms

    # -- reading ---------------------------------------------------------------------

    def _delivery_counts(self, stream: str, msg_ids: Sequence[str]) -> dict[str, int]:
        if not msg_ids:
            return {}
        ordered = sorted(msg_ids, key=_parse_stream_id)
        entries = self.streams.redis.xpending_range(
            self.streams.stream_key(stream),
            self.group,
            min=ordered[0],
            max=ordered[-1],
            count=len(ordered) + 100,
            consumername=self.consumer_name,
        )
        out: dict[str, int] = {}
        for entry in entries:
            raw = entry["message_id"]
            mid = raw.decode() if isinstance(raw, bytes) else str(raw)
            out[mid] = int(entry.get("times_delivered", 1))
        return out

    def _read(self, cursor: str, block_ms: int) -> list[BatchReport]:
        reports: list[BatchReport] = []
        msgs = self.streams.read_group_raw(
            {s: cursor for s in LEDGER_STREAMS},
            self.group,
            self.consumer_name,
            count=self.config.batch_size,
            block_ms=block_ms,
        )
        counts: dict[str, dict[str, int]] = {}
        if cursor != ">" and msgs:
            by_stream: dict[str, list[str]] = defaultdict(list)
            for stream, mid, _ in msgs:
                by_stream[stream].append(mid)
            counts = {s: self._delivery_counts(s, ids) for s, ids in by_stream.items()}
        for stream, mid, fields in msgs:
            report = self.ingest(stream, mid, fields, counts.get(stream, {}).get(mid, 1))
            if report is not None:
                reports.append(report)
        self._read_count = len(msgs)
        return reports

    def recover_own_pending(self) -> list[BatchReport]:
        """Re-read this consumer's own un-acked messages (after a restart)."""
        reports: list[BatchReport] = []
        while True:
            reports.extend(self._read("0", block_ms=0))
            if not self._read_count:
                break
            # Own-pending reads return the same entries until acked: flush to make progress.
            report = self.flush_batch()
            if report is not None:
                reports.append(report)
        self._recovered_own_pending = True
        return reports

    def autoclaim(self, min_idle_ms: int | None = None) -> list[BatchReport]:
        """XAUTOCLAIM stale messages from dead consumers and ingest them."""
        idle = self.config.autoclaim_idle_ms if min_idle_ms is None else min_idle_ms
        reports: list[BatchReport] = []
        for stream in LEDGER_STREAMS:
            claimed = self.streams.autoclaim_raw(
                stream,
                self.group,
                self.consumer_name,
                min_idle_ms=idle,
                count=self.config.autoclaim_count,
            )
            for mid, fields, delivery_count in claimed:
                report = self.ingest(stream, mid, fields, delivery_count)
                if report is not None:
                    reports.append(report)
        self._last_autoclaim_at = _time.monotonic_ns()
        return reports

    def process_available(self, *, flush: bool = True, autoclaim: bool = True) -> list[BatchReport]:
        """Drain everything currently readable (non-blocking); used by tests and replay."""
        reports: list[BatchReport] = []
        if not self._recovered_own_pending:
            reports.extend(self.recover_own_pending())
        if autoclaim:
            reports.extend(self.autoclaim())
        while True:
            reports.extend(self._read(">", block_ms=0))
            if not self._read_count:
                break
        if flush and self._acks:
            report = self.flush_batch()
            if report is not None:
                reports.append(report)
        return reports

    def run_once(self) -> list[BatchReport]:
        """One daemon iteration: periodic autoclaim, blocking read, time-based flush."""
        reports: list[BatchReport] = []
        if not self._recovered_own_pending:
            reports.extend(self.recover_own_pending())
        since_ms = (_time.monotonic_ns() - self._last_autoclaim_at) // 1_000_000
        if since_ms >= self.config.autoclaim_interval_ms:
            reports.extend(self.autoclaim())
        block = self.config.block_ms
        if self._buffer_started_at is not None:
            remaining = self.config.flush_interval_ms - (
                (_time.monotonic_ns() - self._buffer_started_at) // 1_000_000
            )
            block = max(1, min(block, remaining))
        reports.extend(self._read(">", block_ms=block))
        if self._flush_due():
            report = self.flush_batch()
            if report is not None:
                reports.append(report)
        return reports

    def run_forever(self) -> None:
        """Daemon loop; recovers from transient failures by reloading state from Postgres."""
        while not self._stop:
            try:
                self.run_once()
            except (psycopg.Error, redis.RedisError, LedgerError):
                logger.exception("ledger-writer iteration failed; resetting from Postgres")
                self._reset_after_failure()
                _time.sleep(1)
        if self._acks:
            self.flush_batch()

    def _reset_after_failure(self) -> None:
        self._reset_buffer()
        try:
            self._state = self._load_watermark_state()
        except psycopg.Error:
            logger.exception("could not reload watermark state")
        self._recovered_own_pending = False

    # -- flushing --------------------------------------------------------------------

    def _dedupe(self, items: list[BatchItem]) -> tuple[list[BatchItem], list[BatchItem]]:
        """Intra-batch idempotency: duplicates are acked; conflicts go to dlq(conflict)."""
        unique: dict[str, BatchItem] = {}
        duplicates: list[BatchItem] = []
        for item in items:
            first = unique.get(item.idempotency_key)
            if first is None:
                unique[item.idempotency_key] = item
            elif first.mapped.payload_hash == item.mapped.payload_hash:
                duplicates.append(item)
            else:
                self._reject(
                    item.stream,
                    item.msg_id,
                    "conflict",
                    f"idempotency_key {item.idempotency_key!r} repeated in batch with "
                    "different payload_hash",
                    item.mapped.envelope,
                    item.delivery_count,
                )
        return list(unique.values()), duplicates

    def flush_batch(self) -> BatchReport | None:
        """Commit buffered items, publish DLQ + ledger_committed, then XACK (in that order)."""
        if not self._acks and not self._pending_barriers:
            return None

        items, intra_dupes = self._dedupe(self._items)

        prev = self._state
        barriers = dict(prev.barriers)
        barriers.update(self._pending_barriers)
        safe = self._safe_watermark(barriers)
        new_watermark = prev.watermark if safe is None else max(prev.watermark, safe)
        next_seq = prev.batch_seq + 1

        result = self._commit_with_bisect(items, next_seq, new_watermark, barriers, prev)
        result.duplicates[:0] = intra_dupes

        new_max_id = max(prev.max_entry_id, result.max_entry_id)
        # Postgres is now the source of truth for this batch: mirror it in memory.
        self._state = _WatermarkState(next_seq, new_watermark, barriers, new_max_id)

        for item, reason in result.conflicts:
            self._reject(item.stream, item.msg_id, "conflict", reason,
                         item.mapped.envelope, item.delivery_count)
        for item, reason in result.poison:
            self._reject(item.stream, item.msg_id, "poison", reason,
                         item.mapped.envelope, item.delivery_count)

        # 1) XADD dlq
        dlq_by_class: dict[str, int] = defaultdict(int)
        for d in self._dlq:
            self.streams.publish_dlq(
                d.dlq_class,
                d.original,
                d.error,
                d.delivery_count,
                source_stream=d.stream,
                source_message_id=d.msg_id,
            )
            dlq_by_class[d.dlq_class] += 1

        # 2) XADD ledger_committed
        self._last_stream_ids.update(self._batch_stream_ids)
        deltas = [
            {"account": acct, "asset": asset, "amount": _dec_str(amount)}
            for (acct, asset), amount in sorted(result.deltas.items())
            if amount != _ZERO
        ]
        report = BatchReport(
            batch_seq=next_seq,
            prev_watermark=prev.watermark,
            watermark=new_watermark,
            committed=len(result.committed),
            duplicates=len(result.duplicates),
            dlq=len(self._dlq),
            dlq_by_class=dict(dlq_by_class),
            max_entry_id=new_max_id,
            stream_ids=dict(self._last_stream_ids),
            deltas=deltas,
            transfers_barrier=barriers.get(STREAM_TRANSFERS),
            trades_barrier=barriers.get(STREAM_TRADES),
            entry_ids=dict(result.entry_ids),
            acked=len(self._acks),
            bisected=result.bisected,
        )
        envelope = EventEnvelope(
            event_id=f"ledger-committed-{self.stream_scope}-{next_seq}",
            event_type="ledger_committed",
            event_time=new_watermark,
            source="ledger-writer",
            seq=next_seq,
            run_id=self.run_id,
            payload=report.to_payload(),
        )
        report.ledger_committed_id = self.streams.publish(STREAM_LEDGER_COMMITTED, envelope)

        # 3) XACK
        by_stream: dict[str, list[str]] = defaultdict(list)
        for stream, mid in self._acks:
            by_stream[stream].append(mid)
        for stream, ids in by_stream.items():
            self.streams.ack(stream, self.group, *ids)

        self._reset_buffer()
        self._batches_since_trim += 1
        if self.config.trim_every_batches and self._batches_since_trim >= self.config.trim_every_batches:
            self.trim_streams()
        logger.info(
            "batch %d committed=%d dup=%d dlq=%d watermark=%s",
            next_seq, report.committed, report.duplicates, report.dlq, _iso(new_watermark),
        )
        return report

    def trim_streams(self) -> dict[str, int]:
        """XTRIM MINID each input stream below the slowest group's acknowledged position."""
        self._batches_since_trim = 0
        if not self.config.trim_groups:
            return {}
        return {
            s: self.streams.trim_safe_minid(s, list(self.config.trim_groups))
            for s in LEDGER_STREAMS
        }

    # -- commit / bisect -------------------------------------------------------------

    def _commit_with_bisect(
        self,
        items: list[BatchItem],
        batch_seq: int,
        watermark: datetime,
        barriers: Mapping[str, datetime | None],
        prev: _WatermarkState,
    ) -> CommitResult:
        wm_args = (batch_seq, watermark, barriers, prev.max_entry_id)
        try:
            return self._commit_chunk(items, wm_args)
        except Exception as exc:  # noqa: BLE001 - any commit failure triggers bisect
            if not items:
                raise
            logger.warning("batch commit failed (%s); bisecting %d items", exc, len(items))

        result = CommitResult(bisected=True)
        self._bisect(items, result)
        # Watermark/batch_seq persisted in a final transaction after the halves commit.
        final = self._commit_chunk([], (batch_seq, watermark, barriers,
                                        max(prev.max_entry_id, result.max_entry_id)))
        result.merge(final)
        return result

    def _bisect(self, items: list[BatchItem], result: CommitResult) -> None:
        try:
            result.merge(self._commit_chunk(items, None))
            return
        except Exception as exc:  # noqa: BLE001
            if len(items) == 1:
                result.poison.append((items[0], f"commit failed: {type(exc).__name__}: {exc}"))
                return
        mid = len(items) // 2
        self._bisect(items[:mid], result)
        self._bisect(items[mid:], result)

    def _commit_chunk(
        self,
        items: list[BatchItem],
        wm_args: tuple[int, datetime, Mapping[str, datetime | None], int] | None,
    ) -> CommitResult:
        """Commit `items` (and optionally the watermark row) in ONE transaction."""
        result = CommitResult()
        with self.pool.connection() as conn:
            try:
                with conn.cursor() as cur:
                    if items:
                        self._write_entries(cur, items, result)
                    if wm_args is not None:
                        seq, wm, barriers, prev_max = wm_args
                        self._upsert_watermark(
                            cur, seq, wm, barriers, max(prev_max, result.max_entry_id)
                        )
                if self.pre_commit_hook is not None and items:
                    self.pre_commit_hook(items)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return result

    def _write_entries(
        self, cur: psycopg.Cursor[Any], items: list[BatchItem], result: CommitResult
    ) -> None:
        specs = [i.mapped.spec for i in items]
        cur.execute(
            """
            INSERT INTO journal_entries (
                idempotency_key, entry_type, event_time, description, metadata, payload_hash
            )
            SELECT k, t, e, d, m::jsonb, h
            FROM unnest(
                %s::text[], %s::text[], %s::timestamptz[], %s::text[], %s::text[], %s::bytea[]
            ) AS u(k, t, e, d, m, h)
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id, idempotency_key
            """,
            (
                [s.idempotency_key for s in specs],
                [s.entry_type for s in specs],
                [s.event_time for s in specs],
                [s.description for s in specs],
                [json.dumps(s.metadata, separators=(",", ":"), ensure_ascii=False,
                            sort_keys=True) for s in specs],
                [i.mapped.payload_hash for i in items],
            ),
        )
        inserted = {str(k): int(i) for i, k in cur.fetchall()}

        existing = [i for i in items if i.idempotency_key not in inserted]
        if existing:
            self._classify_existing(cur, existing, result)

        new_items = [i for i in items if i.idempotency_key in inserted]
        if not new_items:
            return

        with cur.copy(
            "COPY postings (journal_entry_id, account_id, asset, amount) FROM STDIN"
        ) as copy:
            for item in new_items:
                entry_id = inserted[item.idempotency_key]
                for p in item.mapped.spec.postings:
                    copy.write_row((entry_id, self.accounts[p.account_code].id, p.asset, p.amount))
                    key = (p.account_code, p.asset)
                    result.deltas[key] = result.deltas.get(key, _ZERO) + p.amount

        for item in new_items:
            op = item.mapped.transfer_op
            if op is not None:
                self._apply_transfer_op(cur, op, inserted[item.idempotency_key])
            result.committed.append(item)
            result.entry_ids[item.idempotency_key] = inserted[item.idempotency_key]

    def _classify_existing(
        self, cur: psycopg.Cursor[Any], items: list[BatchItem], result: CommitResult
    ) -> None:
        keys = [i.idempotency_key for i in items]
        cur.execute(
            """
            SELECT id, idempotency_key, entry_type, payload_hash
            FROM journal_entries WHERE idempotency_key = ANY(%s)
            """,
            (keys,),
        )
        rows = {str(r[1]): (int(r[0]), str(r[2]), r[3]) for r in cur.fetchall()}

        legacy_ids = [rows[k][0] for k in keys if k in rows and rows[k][2] is None]
        legacy_postings: dict[int, list[tuple[str, str, Decimal]]] = defaultdict(list)
        if legacy_ids:
            cur.execute(
                """
                SELECT p.journal_entry_id, a.code, p.asset, p.amount
                FROM postings p JOIN accounts a ON a.id = p.account_id
                WHERE p.journal_entry_id = ANY(%s)
                """,
                (legacy_ids,),
            )
            for entry_id, code, asset, amount in cur.fetchall():
                legacy_postings[int(entry_id)].append((str(code), str(asset), Decimal(amount)))

        for item in items:
            row = rows.get(item.idempotency_key)
            if row is None:
                raise LedgerError(
                    f"idempotency_key {item.idempotency_key!r} neither inserted nor found"
                )
            entry_id, entry_type, stored_hash = row
            if stored_hash is not None:
                same = bytes(stored_hash) == item.mapped.payload_hash
            else:
                same = entry_type == item.mapped.spec.entry_type and _canonical(
                    legacy_postings.get(entry_id, [])
                ) == _canonical(item.mapped.posting_tuples())
            if same:
                result.duplicates.append(item)
            else:
                result.conflicts.append(
                    (item, f"idempotency_key {item.idempotency_key!r} already committed "
                           "with a different payload_hash")
                )

    def _apply_transfer_op(self, cur: psycopg.Cursor[Any], op: TransferOp, entry_id: int) -> None:
        if op.op == "initiate":
            cur.execute(
                """
                INSERT INTO internal_transfers (
                    correlation_id, source_account_code, dest_account_code,
                    in_transit_account_code, counterparty_ref, asset, amount,
                    status, initiated_at, expected_by, initiated_entry_id
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'INITIATED', %s, %s, %s)
                """,
                (
                    op.correlation_id, op.source_account, op.dest_account,
                    op.in_transit_account, op.counterparty_ref, op.asset, op.amount,
                    op.event_time, op.expected_by, entry_id,
                ),
            )
            return

        status = "SETTLED" if op.op == "settle" else "FAILED_REVERSED"
        cur.execute(
            """
            UPDATE internal_transfers
            SET status = %s, fee_amount = %s, settled_at = %s,
                final_entry_id = %s, updated_at = NOW()
            WHERE correlation_id = %s
              AND status = 'INITIATED'
              AND source_account_code = %s
              AND dest_account_code = %s
              AND in_transit_account_code = %s
              AND asset = %s
              AND amount = %s
            RETURNING correlation_id
            """,
            (
                status, op.fee, op.event_time, entry_id, op.correlation_id,
                op.source_account, op.dest_account, op.in_transit_account, op.asset, op.amount,
            ),
        )
        if cur.fetchone() is None:
            raise TransferStateError(
                f"No matching INITIATED internal_transfer for correlation_id "
                f"{op.correlation_id!r} ({op.op})"
            )

    def _upsert_watermark(
        self,
        cur: psycopg.Cursor[Any],
        batch_seq: int,
        watermark: datetime,
        barriers: Mapping[str, datetime | None],
        max_entry_id: int,
    ) -> None:
        cur.execute(
            """
            INSERT INTO ledger_watermarks (
                stream_scope, batch_seq, watermark, transfers_barrier, trades_barrier,
                max_entry_id, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (stream_scope) DO UPDATE SET
                batch_seq = EXCLUDED.batch_seq,
                watermark = EXCLUDED.watermark,
                transfers_barrier = EXCLUDED.transfers_barrier,
                trades_barrier = EXCLUDED.trades_barrier,
                max_entry_id = EXCLUDED.max_entry_id,
                updated_at = NOW()
            """,
            (
                self.stream_scope, batch_seq, watermark,
                barriers.get(STREAM_TRANSFERS), barriers.get(STREAM_TRADES), max_entry_id,
            ),
        )


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ledger.writer",
        description="DemoBorsa ledger-writer: transfers/trades → PostgreSQL → ledger_committed",
    )
    parser.add_argument("--dsn", default=os.getenv("DATABASE_URL", DEFAULT_DSN))
    parser.add_argument("--redis-url", default=os.getenv("REDIS_URL", DEFAULT_REDIS_URL))
    parser.add_argument("--run-id", default=os.getenv("RUN_ID", "live"))
    parser.add_argument("--consumer", default=None, help="consumer name within cg:ledger")
    parser.add_argument("--batch-size", type=int, default=500)
    parser.add_argument("--flush-interval-ms", type=int, default=200)
    parser.add_argument("--autoclaim-idle-ms", type=int, default=30_000)
    parser.add_argument("--max-deliveries", type=int, default=5)
    parser.add_argument("--once", action="store_true", help="drain available messages and exit")
    parser.add_argument("--log-level", default="INFO")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    logging.basicConfig(
        level=args.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    config = WriterConfig(
        batch_size=args.batch_size,
        flush_interval_ms=args.flush_interval_ms,
        autoclaim_idle_ms=args.autoclaim_idle_ms,
        max_deliveries=args.max_deliveries,
    )
    redis_client = redis.Redis.from_url(args.redis_url)
    with LedgerWriter(
        args.dsn, redis_client, run_id=args.run_id, consumer_name=args.consumer, config=config
    ) as writer:
        if args.once:
            reports = writer.process_available()
            for r in reports:
                print(json.dumps(r.to_payload(), ensure_ascii=False))
            return 0

        def _handle_signal(signum: int, _frame: Any) -> None:
            logger.info("signal %d received; stopping", signum)
            writer.stop()

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)
        writer.run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
