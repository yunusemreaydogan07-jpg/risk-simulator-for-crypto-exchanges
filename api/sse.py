"""Server-Sent Events bridge: Redis Streams (group-free XREAD) -> ``GET /stream``.

SYSTEM_DESIGN §2.2: the api fans out ``ledger_committed``, ``metrics``, ``breaches`` and
``dlq`` to dashboards. Design rules:

* Group-free ``XREAD`` only. No consumer group (``cg:*``) is ever created, so the
  ``XTRIM MINID`` safe-trim logic (which looks at group positions) is unaffected.
* Every SSE connection opens its own synchronous Redis client and always closes it; the
  blocking ``XREAD`` runs in a worker thread (``asyncio.to_thread``) with a short block so
  the event loop stays responsive and client disconnects are noticed within ~0.5 s.
* Resume token = composite cursor ``ledger_committed=1-0;metrics=2-1;breaches=0-0;dlq=0-0``
  used as the SSE ``id:``; browsers echo it back as ``Last-Event-ID``.
* No ``Last-Event-ID``: cursors start at each stream's current tail and an initial PG
  ``snapshot`` frame is sent. If a requested cursor has been trimmed away, a
  ``trimmed_fallback`` snapshot is sent and that stream resumes from its tail.
* The snapshot is built from read-only PG sessions only (``state.pg()``).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any

import psycopg
import redis
from fastapi import Request
from fastapi.responses import StreamingResponse

from api.app import ApiState, _decode, _loads_decimal, jsonable
from events.streams import (
    STREAM_BREACHES,
    STREAM_DLQ,
    STREAM_LEDGER_COMMITTED,
    STREAM_METRICS,
)

STREAMS: tuple[str, ...] = (
    STREAM_LEDGER_COMMITTED,
    STREAM_METRICS,
    STREAM_BREACHES,
    STREAM_DLQ,
)
ZERO_ID = "0-0"
XREAD_BLOCK_MS = 500
XREAD_COUNT = 100

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


# --------------------------------------------------------------------------------------
# Stream-id / cursor helpers
# --------------------------------------------------------------------------------------


def parse_id(stream_id: str | None) -> tuple[int, int] | None:
    """``"1700-3"`` -> ``(1700, 3)``; ``None`` if malformed. A bare ``"1700"`` is ``(1700, 0)``."""
    if stream_id is None:
        return None
    text = str(stream_id).strip()
    if not text:
        return None
    ms_s, sep, seq_s = text.partition("-")
    try:
        ms = int(ms_s)
        seq = int(seq_s) if sep else 0
    except ValueError:
        return None
    if ms < 0 or seq < 0:
        return None
    return ms, seq


def format_id(pair: tuple[int, int]) -> str:
    return f"{pair[0]}-{pair[1]}"


def parse_cursor(header: str | None) -> dict[str, str]:
    """Parse a composite cursor; unknown streams ignored, missing/garbled ones -> ``0-0``."""
    cursors = {name: ZERO_ID for name in STREAMS}
    if not header:
        return cursors
    for part in header.split(";"):
        name, sep, value = part.partition("=")
        name = name.strip()
        if not sep or name not in cursors:
            continue
        pair = parse_id(value)
        if pair is not None:
            cursors[name] = format_id(pair)
    return cursors


def serialize_cursor(cursors: dict[str, str]) -> str:
    return ";".join(f"{name}={cursors.get(name, ZERO_ID)}" for name in STREAMS)


def frame(event: str, data: Any, event_id: str | None = None) -> str:
    body = json.dumps(jsonable(data), ensure_ascii=False, separators=(",", ":"))
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {body}\n\n"


# --------------------------------------------------------------------------------------
# PG snapshot (read-only)
# --------------------------------------------------------------------------------------


def build_snapshot(state: ApiState, reason: str) -> dict[str, Any]:
    """Compact PG summary the dashboard can render without further calls."""
    metrics = state.latest_metrics()
    as_of = max((m["as_of"] for m in metrics.values()), default=None)
    counts = {"GREEN": 0, "YELLOW": 0, "RED": 0}
    total = 0
    pending = 0
    for item in state.limits_view():
        total += 1
        colour = str(item.get("colour") or "GREEN")
        counts[colour] = counts.get(colour, 0) + 1
        pending += len(item.get("pending_actions") or [])
    breaches = 0
    note_id: int | None = None
    with state.pg() as conn:
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM limit_breaches WHERE run_id = %s", (state.run_id,)
            ).fetchone()
            breaches = int(row[0]) if row else 0
        except psycopg.errors.UndefinedTable:
            conn.rollback()
        try:
            row = conn.execute(
                "SELECT MAX(id) FROM agent_notes WHERE run_id = %s", (state.run_id,)
            ).fetchone()
            note_id = int(row[0]) if row and row[0] is not None else None
        except psycopg.errors.UndefinedTable:
            conn.rollback()
    return {
        "run_id": state.run_id,
        "reason": reason,
        "as_of": as_of,
        "status": "ok",
        "metrics_kinds": sorted(metrics),
        "limits_summary": {
            "total": total,
            "green": counts.get("GREEN", 0),
            "yellow": counts.get("YELLOW", 0),
            "red": counts.get("RED", 0),
            "pending_actions": pending,
        },
        "recent_breaches_count": breaches,
        "latest_note_id": note_id,
    }


# --------------------------------------------------------------------------------------
# Redis reads (blocking; always called through asyncio.to_thread)
# --------------------------------------------------------------------------------------


def _tail_id(r: redis.Redis, key: str) -> str:
    rows = r.xrevrange(key, count=1)
    return _decode(rows[0][0]) if rows else ZERO_ID


def _tails(r: redis.Redis, state: ApiState) -> dict[str, str]:
    return {name: _tail_id(r, state.key(name)) for name in STREAMS}


def _is_trimmed(r: redis.Redis, key: str, cursor: str) -> bool:
    """True when the entry the client last saw has been evicted from the stream."""
    cur = parse_id(cursor)
    if cur is None or cur == (0, 0):
        return False
    first = r.xrange(key, count=1)
    if not first:
        return True  # something was seen before, nothing is left now
    earliest = parse_id(_decode(first[0][0]))
    return earliest is not None and cur < earliest


def _read(
    r: redis.Redis, state: ApiState, cursors: dict[str, str], block_ms: int
) -> list[tuple[str, str, dict[str, str]]]:
    keys = {state.key(name): cursors[name] for name in STREAMS}
    by_key = {state.key(name): name for name in STREAMS}
    resp = r.xread(keys, count=XREAD_COUNT, block=max(1, block_ms))
    out: list[tuple[str, str, dict[str, str]]] = []
    for key, entries in resp or []:
        name = by_key.get(_decode(key))
        if name is None:
            continue
        for msg_id, raw in entries:
            fields = {str(_decode(k)): _decode(v) for k, v in raw.items()}
            out.append((name, _decode(msg_id), fields))
    return out


def _event_data(name: str, msg_id: str, fields: dict[str, str]) -> dict[str, Any]:
    payload: Any = None
    raw = fields.get("payload")
    if raw:
        try:
            payload = _loads_decimal(raw)
        except ValueError:
            payload = raw
    if name == STREAM_DLQ:
        original: Any = None
        raw_original = fields.get("original_json")
        if raw_original:
            try:
                original = _loads_decimal(raw_original)
            except ValueError:
                original = raw_original
        if isinstance(payload, dict):
            payload = {**payload}
            if original is not None:
                payload.setdefault("original", original)
        elif original is not None:
            payload = {"original": original}
    return {
        "stream": name,
        "stream_id": msg_id,
        "event_id": fields.get("event_id"),
        "event_type": fields.get("event_type"),
        "event_time": fields.get("event_time"),
        "correlation_id": fields.get("correlation_id") or None,
        "payload": payload,
    }


# --------------------------------------------------------------------------------------
# Generator + response
# --------------------------------------------------------------------------------------


async def event_stream(
    *,
    state: ApiState,
    request: Request,
    last_event_id: str | None,
    max_events: int | None,
    timeout_seconds: float | None,
    keepalive_seconds: float,
) -> AsyncIterator[str]:
    started = time.monotonic()
    deadline = None if timeout_seconds is None else started + timeout_seconds
    emitted = 0
    last_frame = started
    r = redis.Redis.from_url(state.redis_url, socket_connect_timeout=2, socket_timeout=5)
    try:
        try:
            if last_event_id and last_event_id.strip():
                cursors = parse_cursor(last_event_id)
                trimmed = [
                    n for n in STREAMS
                    if await asyncio.to_thread(_is_trimmed, r, state.key(n), cursors[n])
                ]
                if trimmed:
                    tails = await asyncio.to_thread(_tails, r, state)
                    for n in trimmed:
                        cursors[n] = tails[n]
                    snap = await asyncio.to_thread(build_snapshot, state, "trimmed_fallback")
                    yield frame("snapshot", snap, serialize_cursor(cursors))
                    emitted += 1
                    last_frame = time.monotonic()
            else:
                cursors = await asyncio.to_thread(_tails, r, state)
                snap = await asyncio.to_thread(build_snapshot, state, "initial")
                yield frame("snapshot", snap, serialize_cursor(cursors))
                emitted += 1
                last_frame = time.monotonic()

            while True:
                if max_events is not None and emitted >= max_events:
                    return
                now = time.monotonic()
                if deadline is not None and now >= deadline:
                    return
                if await request.is_disconnected():
                    return
                if now - last_frame >= keepalive_seconds:
                    yield frame("heartbeat", {
                        "ts": datetime.now(timezone.utc).isoformat(),
                        "run_id": state.run_id,
                    })
                    last_frame = time.monotonic()
                    continue
                wait_ms = XREAD_BLOCK_MS
                wait_ms = min(wait_ms, int((last_frame + keepalive_seconds - now) * 1000) + 1)
                if deadline is not None:
                    wait_ms = min(wait_ms, int((deadline - now) * 1000) + 1)
                batch = await asyncio.to_thread(_read, r, state, cursors, wait_ms)
                for name, msg_id, fields in batch:
                    cursors[name] = msg_id
                    yield frame(
                        name, _event_data(name, msg_id, fields), serialize_cursor(cursors)
                    )
                    emitted += 1
                    last_frame = time.monotonic()
                    if max_events is not None and emitted >= max_events:
                        return
        except redis.RedisError as exc:
            yield frame("error", {"error": "redis", "detail": str(exc), "run_id": state.run_id})
    finally:
        await asyncio.to_thread(r.close)


def stream_response(
    *,
    state: ApiState,
    request: Request,
    last_event_id: str | None,
    max_events: int | None,
    timeout_seconds: float | None,
    keepalive_seconds: float,
) -> StreamingResponse:
    return StreamingResponse(
        event_stream(
            state=state,
            request=request,
            last_event_id=last_event_id,
            max_events=max_events,
            timeout_seconds=timeout_seconds,
            keepalive_seconds=keepalive_seconds,
        ),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )
