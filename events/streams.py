"""Redis Streams client, consumer-group recovery, DLQ, and MINID trimming."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

import redis
from redis.exceptions import ResponseError

from events.envelope import EventEnvelope

STREAM_PRICES = "prices"
STREAM_TRANSFERS = "transfers"
STREAM_TRADES = "trades"
STREAM_LEDGER_COMMITTED = "ledger_committed"
STREAM_METRICS = "metrics"
STREAM_BREACHES = "breaches"
STREAM_APPROVALS = "approvals"
STREAM_DLQ = "dlq"

CG_LEDGER = "cg:ledger"
CG_RISK = "cg:risk"
CG_SIM = "cg:sim"
CG_LIMITS = "cg:limits"
CG_AGENT = "cg:agent"

PX_LAST_KEY = "px:last"

DLQClass = Literal["validation", "conflict", "poison", "late"]


def scoped_key(name: str, run_id: str | None) -> str:
    """Prefix a Redis key with run_id unless running in live mode."""
    if run_id is not None and run_id.strip() and run_id.strip() != "live":
        return f"{run_id.strip()}:{name}"
    return name


def _decode(val: str | bytes) -> str:
    return val.decode("utf-8") if isinstance(val, bytes) else str(val)


def _decode_mapping(mapping: Mapping[Any, Any]) -> dict[str, str]:
    return {_decode(k): _decode(v) for k, v in mapping.items()}


def _parse_stream_id(stream_id: str) -> tuple[int, int]:
    ms_str, seq_str = stream_id.split("-", 1)
    return int(ms_str), int(seq_str)


def _decrement_stream_id(stream_id: str) -> str:
    """Return the immediate predecessor ID so XTRIM MINID preserves stream_id itself."""
    ms, seq = _parse_stream_id(stream_id)
    if seq > 0:
        return f"{ms}-{seq - 1}"
    if ms > 0:
        return f"{ms - 1}-18446744073709551615"
    return "0-0"


class StreamClient:
    """Thin Redis Streams wrapper enforcing consumer groups, DLQ, and MINID trimming."""

    def __init__(
        self,
        redis_client: redis.Redis[Any],
        run_id: str = "live",
    ) -> None:
        self.redis = redis_client
        self.run_id = run_id.strip() if run_id and run_id.strip() else "live"

    def stream_key(self, name: str) -> str:
        """Resolve the run-scoped Redis key for a stream or hash name."""
        return scoped_key(name, self.run_id)

    def ensure_group(
        self,
        stream: str,
        group: str,
        start_id: str = "0",
    ) -> None:
        """Create consumer group (and stream if missing) idempotently."""
        key = self.stream_key(stream)
        try:
            self.redis.xgroup_create(key, group, id=start_id, mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def publish(self, stream: str, envelope: EventEnvelope) -> str:
        """Publish an EventEnvelope to a stream using XADD without MAXLEN."""
        key = self.stream_key(stream)
        msg_id = self.redis.xadd(key, envelope.to_redis_fields())  # type: ignore[arg-type]
        return _decode(msg_id)

    def publish_raw(self, stream: str, fields: Mapping[str, str]) -> str:
        """Publish raw string fields to a stream using XADD without MAXLEN."""
        key = self.stream_key(stream)
        msg_id = self.redis.xadd(key, dict(fields))  # type: ignore[arg-type]
        return _decode(msg_id)

    def read_group_raw(
        self,
        streams: Mapping[str, str],
        group: str,
        consumer: str,
        count: int = 500,
        block_ms: int = 200,
    ) -> list[tuple[str, str, dict[str, str]]]:
        """Read pending or new entries as raw decoded field dicts."""
        if not streams:
            return []
        key_to_logical = {self.stream_key(name): name for name in streams}
        redis_streams = {
            self.stream_key(name): cursor for name, cursor in streams.items()
        }
        reply = self.redis.xreadgroup(
            groupname=group,
            consumername=consumer,
            streams=redis_streams,  # type: ignore[arg-type]
            count=count,
            block=block_ms if block_ms > 0 else None,
        )
        results: list[tuple[str, str, dict[str, str]]] = []
        if not reply:
            return results
        for raw_key, entries in reply:
            logical_name = key_to_logical.get(_decode(raw_key), _decode(raw_key))
            for raw_id, raw_fields in entries:
                results.append(
                    (logical_name, _decode(raw_id), _decode_mapping(raw_fields))
                )
        return results

    def read_group(
        self,
        streams: Mapping[str, str],
        group: str,
        consumer: str,
        count: int = 500,
        block_ms: int = 200,
    ) -> list[tuple[str, str, EventEnvelope]]:
        """Read entries from consumer group and parse into EventEnvelope."""
        raw_items = self.read_group_raw(
            streams=streams,
            group=group,
            consumer=consumer,
            count=count,
            block_ms=block_ms,
        )
        return [
            (stream_name, msg_id, EventEnvelope.from_redis_fields(fields))
            for stream_name, msg_id, fields in raw_items
        ]

    def ack(self, stream: str, group: str, *message_ids: str) -> int:
        """Acknowledge processed message IDs on a stream consumer group."""
        if not message_ids:
            return 0
        key = self.stream_key(stream)
        return int(self.redis.xack(key, group, *message_ids))

    def _pending_delivery_counts(
        self,
        key: str,
        group: str,
        count: int,
    ) -> dict[str, int]:
        pending_entries = self.redis.xpending_range(
            key,
            group,
            min="-",
            max="+",
            count=max(count, 100),
        )
        counts: dict[str, int] = {}
        for item in pending_entries:
            msg_id = _decode(item["message_id"])
            counts[msg_id] = int(item.get("times_delivered", 1))
        return counts

    def autoclaim_raw(
        self,
        stream: str,
        group: str,
        consumer: str,
        min_idle_ms: int = 30_000,
        count: int = 100,
    ) -> list[tuple[str, dict[str, str], int]]:
        """Claim stale pending messages and return (msg_id, raw_fields, delivery_count)."""
        key = self.stream_key(stream)
        before_counts = self._pending_delivery_counts(key, group, count)
        res = self.redis.xautoclaim(
            key,
            group,
            consumer,
            min_idle_time=min_idle_ms,
            start_id="0-0",
            count=count,
        )
        claimed_entries = res[1] if len(res) >= 2 else []
        after_counts = self._pending_delivery_counts(key, group, count)

        claimed: list[tuple[str, dict[str, str], int]] = []
        for raw_id, raw_fields in claimed_entries:
            msg_id = _decode(raw_id)
            if raw_fields is None:
                continue
            delivery_count = after_counts.get(
                msg_id, before_counts.get(msg_id, 1) + 1
            )
            claimed.append((msg_id, _decode_mapping(raw_fields), delivery_count))
        return claimed

    def autoclaim(
        self,
        stream: str,
        group: str,
        consumer: str,
        min_idle_ms: int = 30_000,
        count: int = 100,
    ) -> list[tuple[str, EventEnvelope, int]]:
        """Claim stale pending messages and return (msg_id, EventEnvelope, delivery_count)."""
        raw_claimed = self.autoclaim_raw(
            stream=stream,
            group=group,
            consumer=consumer,
            min_idle_ms=min_idle_ms,
            count=count,
        )
        return [
            (msg_id, EventEnvelope.from_redis_fields(fields), delivery_count)
            for msg_id, fields, delivery_count in raw_claimed
        ]

    def publish_dlq(
        self,
        dlq_class: DLQClass,
        raw_envelope: Mapping[str, Any] | EventEnvelope,
        error: str,
        delivery_count: int = 1,
        *,
        source_stream: str | None = None,
        source_message_id: str | None = None,
    ) -> str:
        """Publish a rejected/poison/late/conflict message to the DLQ stream."""
        now_utc = datetime.now(timezone.utc)
        if isinstance(raw_envelope, EventEnvelope):
            original: dict[str, Any] = raw_envelope.to_dict()
            event_time = raw_envelope.event_time
            corr_id = raw_envelope.correlation_id
            orig_id = raw_envelope.event_id
        else:
            original = {
                _decode(k): (v.decode("utf-8") if isinstance(v, bytes) else v)
                for k, v in raw_envelope.items()
            }
            event_time = now_utc
            corr_raw = original.get("correlation_id")
            corr_id = str(corr_raw) if corr_raw else None
            orig_id = str(original.get("event_id") or uuid4().hex)

        dlq_envelope = EventEnvelope(
            event_id=f"dlq-{dlq_class}-{orig_id}-{uuid4().hex[:8]}",
            event_type="dlq",
            event_time=event_time,
            source="dlq",
            schema_version=1,
            seq=0,
            correlation_id=corr_id,
            run_id=self.run_id,
            emitted_at=now_utc,
            payload={
                "dlq_class": dlq_class,
                "error": error,
                "delivery_count": delivery_count,
                "source_stream": source_stream,
                "source_message_id": source_message_id,
                "original": original,
            },
        )
        key = self.stream_key(STREAM_DLQ)
        fields = dlq_envelope.to_redis_fields()
        fields["dlq_class"] = dlq_class
        fields["error"] = error
        fields["delivery_count"] = str(delivery_count)
        fields["original_json"] = json.dumps(original, default=str, ensure_ascii=False)
        msg_id = self.redis.xadd(key, fields)  # type: ignore[arg-type]
        return _decode(msg_id)

    def trim_safe_minid(self, stream: str, groups: Sequence[str]) -> int:
        """Trim stream up to the minimum acknowledged ID across all specified groups."""
        if not groups:
            return 0
        key = self.stream_key(stream)
        if not self.redis.exists(key):
            return 0

        raw_groups = self.redis.xinfo_groups(key)
        group_info = {_decode(g["name"]): g for g in raw_groups}

        safe_thresholds: list[str] = []
        for grp in groups:
            info = group_info.get(grp)
            if info is None:
                return 0

            last_delivered = _decode(info.get("last-delivered-id", "0-0"))
            pending_count = int(info.get("pending", 0))
            if pending_count > 0:
                summary = self.redis.xpending(key, grp)
                min_pending = summary.get("min") if isinstance(summary, dict) else None
                if min_pending:
                    safe_thresholds.append(_decrement_stream_id(_decode(min_pending)))
                    continue
            safe_thresholds.append(last_delivered)

        if not safe_thresholds:
            return 0

        min_id = min(safe_thresholds, key=_parse_stream_id)
        if _parse_stream_id(min_id) <= (0, 0):
            return 0
        return int(self.redis.xtrim(key, minid=min_id, approximate=False))
