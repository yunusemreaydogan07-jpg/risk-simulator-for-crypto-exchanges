"""Canonical 10-field event envelope and deterministic payload hashing."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any


def parse_aware_utc(value: datetime | str, field_name: str) -> datetime:
    """Parse an ISO-8601 string or timezone-aware datetime into UTC."""
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{field_name} cannot be an empty string")
        if stripped.endswith("Z") or stripped.endswith("z"):
            stripped = stripped[:-1] + "+00:00"
        dt = datetime.fromisoformat(stripped)
    elif isinstance(value, datetime):
        dt = value
    else:
        raise ValueError(
            f"{field_name} must be a datetime or ISO-8601 string, got {type(value).__name__}"
        )

    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return dt.astimezone(timezone.utc)


def parse_decimal_str(
    value: Any,
    field_name: str,
    *,
    allow_zero: bool = False,
) -> Decimal:
    """Validate and parse a numeric field into Decimal, rejecting bool and float."""
    if isinstance(value, bool):
        raise ValueError(f"{field_name} cannot be a boolean")
    if isinstance(value, float):
        raise ValueError(
            f"{field_name} cannot be a float; pass Decimal, int, or decimal string"
        )

    if isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, int):
        parsed = Decimal(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{field_name} cannot be empty")
        try:
            parsed = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid decimal value for {field_name}: {value!r}") from exc
    else:
        raise ValueError(
            f"Unsupported type for {field_name}: {type(value).__name__}"
        )

    if not parsed.is_finite():
        raise ValueError(f"{field_name} must be finite, got {value!r}")
    if not allow_zero and parsed == Decimal("0"):
        raise ValueError(f"{field_name} cannot be zero")
    return parsed


def compute_payload_hash(
    entry_type: str,
    postings: Sequence[tuple[str, str, Decimal]],
) -> bytes:
    """Compute a deterministic 32-byte SHA-256 digest of entry_type and canonical postings."""
    normalized_type = entry_type.strip()
    canonical_postings = sorted(
        (
            account_code.strip(),
            asset.strip().upper(),
            str(amount.normalize()),
        )
        for account_code, asset, amount in postings
    )
    canonical_json = json.dumps(
        {"entry_type": normalized_type, "postings": canonical_postings},
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical_json.encode("utf-8")).digest()


def _decode_redis_value(val: str | bytes) -> str:
    if isinstance(val, bytes):
        return val.decode("utf-8")
    return val


@dataclass
class EventEnvelope:
    """10-field canonical event envelope shared across all Redis Streams."""

    event_id: str
    event_type: str
    event_time: datetime
    source: str
    schema_version: int = 1
    seq: int = 0
    correlation_id: str | None = None
    run_id: str = "live"
    emitted_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, str) or not self.event_id.strip():
            raise ValueError("event_id must be a non-empty string")
        self.event_id = self.event_id.strip()

        if not isinstance(self.event_type, str) or not self.event_type.strip():
            raise ValueError("event_type must be a non-empty string")
        self.event_type = self.event_type.strip()

        self.event_time = parse_aware_utc(self.event_time, "event_time")

        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("source must be a non-empty string")
        self.source = self.source.strip()

        if isinstance(self.schema_version, bool) or not isinstance(self.schema_version, int):
            self.schema_version = int(self.schema_version)
        if self.schema_version < 1:
            raise ValueError("schema_version must be >= 1")

        if isinstance(self.seq, bool):
            raise ValueError("seq cannot be a boolean")
        self.seq = int(self.seq)
        if self.seq < 0:
            raise ValueError("seq must be >= 0")

        if self.correlation_id is not None:
            if not isinstance(self.correlation_id, str):
                raise ValueError("correlation_id must be a string or None")
            stripped_corr = self.correlation_id.strip()
            self.correlation_id = stripped_corr if stripped_corr else None

        if not isinstance(self.run_id, str) or not self.run_id.strip():
            raise ValueError("run_id must be a non-empty string")
        self.run_id = self.run_id.strip()

        self.emitted_at = parse_aware_utc(self.emitted_at, "emitted_at")

        if self.payload is None:
            self.payload = {}
        elif not isinstance(self.payload, dict):
            raise ValueError("payload must be a dict")

    @property
    def idempotency_key(self) -> str:
        """Return the canonical idempotency key (`source:event_id`)."""
        return f"{self.source}:{self.event_id}"

    def to_dict(self) -> dict[str, Any]:
        """Serialize envelope into a JSON-compatible dictionary."""
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "event_time": self.event_time.isoformat(),
            "source": self.source,
            "schema_version": self.schema_version,
            "seq": self.seq,
            "correlation_id": self.correlation_id,
            "run_id": self.run_id,
            "emitted_at": self.emitted_at.isoformat(),
            "payload": self.payload,
        }

    def to_redis_fields(self) -> dict[str, str]:
        """Serialize envelope into flat Redis Stream string key-value fields."""
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "event_time": self.event_time.isoformat(),
            "source": self.source,
            "schema_version": str(self.schema_version),
            "seq": str(self.seq),
            "correlation_id": self.correlation_id or "",
            "run_id": self.run_id,
            "emitted_at": self.emitted_at.isoformat(),
            "payload": json.dumps(self.payload, separators=(",", ":"), ensure_ascii=False),
        }

    @classmethod
    def from_redis_fields(
        cls,
        fields: Mapping[str | bytes, str | bytes],
    ) -> EventEnvelope:
        """Deserialize an EventEnvelope from Redis Stream entry fields."""
        decoded = {
            _decode_redis_value(k): _decode_redis_value(v)
            for k, v in fields.items()
        }
        if "envelope" in decoded and "event_id" not in decoded:
            raw_obj = json.loads(decoded["envelope"])
        else:
            raw_obj = decoded

        raw_payload = raw_obj.get("payload", {})
        if isinstance(raw_payload, str):
            payload = json.loads(raw_payload) if raw_payload.strip() else {}
        elif isinstance(raw_payload, dict):
            payload = raw_payload
        else:
            raise ValueError(f"Invalid payload field type: {type(raw_payload).__name__}")

        corr_raw = raw_obj.get("correlation_id")
        corr = corr_raw if corr_raw else None

        return cls(
            event_id=raw_obj["event_id"],
            event_type=raw_obj["event_type"],
            event_time=raw_obj["event_time"],
            source=raw_obj["source"],
            schema_version=int(raw_obj.get("schema_version", 1)),
            seq=int(raw_obj.get("seq", 0)),
            correlation_id=corr,
            run_id=raw_obj.get("run_id", "live"),
            emitted_at=raw_obj.get("emitted_at", raw_obj["event_time"]),
            payload=payload,
        )
