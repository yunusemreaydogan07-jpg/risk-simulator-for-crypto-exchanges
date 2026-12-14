"""FastAPI application (`api` process, SYSTEM_DESIGN §2.2, FR-8.1, FR-6.4, NFR-9, NFR-12).

All reads use read-only PostgreSQL sessions. There are exactly two write paths, each with
its own write connection executing one fixed statement:

* ``POST /internal/notes`` (Hafta 7, NFR-9): ``NoteWriter`` INSERTs into ``agent_notes``
  only. Called by agent-runner's own code after number verification; it is NOT one of the
  LLM's tools (those are the read-only ``GET /agent/tools/*`` views, ``api.agent_tools``).
* ``POST /actions/{id}/decision`` (ADR-0004): it updates only the decision fields of
``action_requests`` (``decision``, ``decided_by``, ``decided_at``, ``reason``,
``decision_as_of``) through ``DecisionWriter`` — a separate write-enabled connection that
executes a single fixed UPDATE statement — and then XADDs to ``approvals``. Nothing here
moves money: the limit-engine only records the decision.

Sources:

* PostgreSQL (read-only sessions: ``default_transaction_read_only=on``): ``ledger_watermarks``,
  ``metric_snapshots`` / ``price_snapshots`` (written by ``risk-engine``), ledger postings and
  ``internal_transfers`` for on-demand views.
* Redis: ``px:last`` hash (latest prices, run-scoped), stream consumer-group info and ``dlq``.
  The api never reads the ``prices`` stream (§2.6).

Every Decimal is serialized as a JSON string, never a float (ADR-0003). JSONB payloads are
decoded with ``parse_float=Decimal`` so numbers survive the round trip exactly.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from typing import Any

import psycopg
import redis
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.types.json import set_json_loads

from events.envelope import EventEnvelope, parse_aware_utc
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
from limits.config import (
    DEFAULT_LIMITS_CONFIG_PATH,
    MESSAGE_KIND,
    LimitsConfig,
    load_limits_config,
    observe,
)
from limits.store import (
    ACTION_SELECT,
    ACTION_STATUSES,
    BREACH_SELECT,
    ActionRecord,
    BreachRecord,
    derive_limit_status,
)
from api import agent_tools
from api.notes import NOTE_KINDS, NOTE_SELECT, NoteRecord, NoteWriter, subject_key_for
from valuation.models import PricePoint
from valuation.mtm import MarkToMarketEngine

DEFAULT_DSN = os.getenv("DATABASE_URL", "postgresql://risk:riskpass@localhost:5432/demoborsa_risk")
DEFAULT_REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

# Metric kinds written by risk-engine (risk/engine.py providers).
KIND_VALUATION = "valuation"
KIND_NET_OPEN_POSITION = "net_open_position"
KIND_MARKET_RISK = "market_risk"
KIND_LCR = "lcr"
KIND_COUNTERPARTY = "counterparty"
KIND_STRESS = "stress"
KIND_SLIPPAGE = "slippage"

DEFAULT_CORS_ORIGINS = ("http://localhost:3000", "http://127.0.0.1:3000")

# Streams whose consumer groups are reported by /health (expected groups per §2.3).
HEALTH_STREAMS: dict[str, tuple[str, ...]] = {
    STREAM_PRICES: (CG_RISK,),
    STREAM_TRANSFERS: (CG_LEDGER,),
    STREAM_TRADES: (CG_LEDGER,),
    STREAM_LEDGER_COMMITTED: (CG_RISK, CG_SIM),
    STREAM_METRICS: (CG_LIMITS,),
    STREAM_BREACHES: (CG_AGENT,),
    STREAM_APPROVALS: (CG_LIMITS,),
}
DLQ_SCAN_LIMIT = 10_000
MAX_HISTORY_LIMIT = 1000

_METRIC_COLUMNS = (
    "id",
    "run_id",
    "as_of",
    "kind",
    "ledger_watermark",
    "max_entry_id",
    "price_snapshot_id",
    "price_snapshot_hash",
    "stale_inputs",
    "partial",
    "payload",
    "computed_at",
)
_METRIC_SELECT = sql.SQL(
    """
    SELECT m.id, m.run_id, m.as_of, m.kind, m.ledger_watermark, m.max_entry_id,
           m.price_snapshot_id, encode(ps.content_hash, 'hex'), m.stale_inputs, m.partial,
           m.payload, m.computed_at
    FROM metric_snapshots m
    LEFT JOIN price_snapshots ps ON ps.id = m.price_snapshot_id
    """
)


# --------------------------------------------------------------------------------------
# JSON encoding (Decimal -> str, never float)
# --------------------------------------------------------------------------------------


def jsonable(obj: Any) -> Any:
    """Recursively convert to JSON-safe values: Decimal/float -> str, datetime -> isoformat."""
    if isinstance(obj, bool) or obj is None or isinstance(obj, (str, int)):
        return obj
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, float):
        return str(Decimal(repr(obj)))
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return bytes(obj).hex()
    if isinstance(obj, Mapping):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (set, frozenset)):
        return sorted(jsonable(v) for v in obj)
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    if hasattr(obj, "to_dict"):
        return jsonable(obj.to_dict())
    return str(obj)


class DecimalJSONResponse(JSONResponse):
    """JSONResponse that never emits floats (bypasses FastAPI's jsonable_encoder)."""

    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return json.dumps(
            jsonable(content), ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")


def _ok(body: Any, status_code: int = 200) -> DecimalJSONResponse:
    return DecimalJSONResponse(body, status_code=status_code)


_loads_decimal = partial(json.loads, parse_float=Decimal)


def read_only_dsn(dsn: str) -> str:
    """Return `dsn` with `default_transaction_read_only=on` so PG itself rejects writes."""
    params = conninfo_to_dict(dsn)
    options = str(params.get("options") or "")
    if "default_transaction_read_only" not in options:
        options = (options + " -c default_transaction_read_only=on").strip()
    params["options"] = options
    params.setdefault("connect_timeout", "3")
    return make_conninfo(**params)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _seconds(delta: Any) -> str | None:
    return None if delta is None else str(Decimal(str(delta.total_seconds())))


def _parse_as_of(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return parse_aware_utc(value, "as_of")
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=f"invalid as_of: {exc}") from exc


def resolve_cors_origins(cors_origins: Sequence[str] | None) -> list[str]:
    """Explicit list, else env ``CORS_ORIGINS`` (comma-separated), else the dashboard defaults."""
    if cors_origins is None:
        raw = os.getenv("CORS_ORIGINS")
        cors_origins = raw.split(",") if raw is not None else list(DEFAULT_CORS_ORIGINS)
    out = [o.strip() for o in cors_origins if o and o.strip()]
    if "*" in out:
        return ["*"]
    return out or list(DEFAULT_CORS_ORIGINS)


def _decode(v: Any) -> Any:
    return v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else v


# --------------------------------------------------------------------------------------
# Application state / data access
# --------------------------------------------------------------------------------------


class DecisionWriter:
    """The api's single write path (FR-6.4, ADR-0004, SYSTEM_DESIGN §2.2 PG ownership).

    Opens its own write-enabled connection per call and executes exactly one fixed
    statement: the UPDATE of the decision fields of one undecided, approval-requiring
    ``action_requests`` row of this run. It never touches ``status`` (limit-engine owns it)
    nor any other table.
    """

    _UPDATE = (
        """
        UPDATE action_requests
        SET decision = %s, decided_by = %s, decided_at = %s, reason = %s,
            decision_as_of = COALESCE(%s, as_of)
        WHERE id = %s AND run_id = %s AND requires_approval
          AND status = 'PENDING_APPROVAL' AND decision IS NULL
        RETURNING """
        + ACTION_SELECT.removeprefix("SELECT ").removesuffix(" FROM action_requests")
    )

    def __init__(self, dsn: str, run_id: str) -> None:
        params = conninfo_to_dict(dsn)
        params.setdefault("connect_timeout", "3")
        params["options"] = (str(params.get("options") or "") + " -c statement_timeout=5000").strip()
        self._dsn = make_conninfo(**params)
        self.run_id = run_id

    def decide(
        self,
        action_id: int,
        *,
        decision: str,
        decided_by: str,
        reason: str,
        decided_at: datetime,
        decision_as_of: datetime | None,
    ) -> ActionRecord | None:
        """Record the decision; None if the row is not an undecided pending request."""
        with psycopg.connect(self._dsn) as conn:
            row = conn.execute(
                self._UPDATE,
                (decision, decided_by, decided_at, reason, decision_as_of, action_id,
                 self.run_id),
            ).fetchone()
        return ActionRecord.from_row(row) if row else None


class DecisionIn(BaseModel):
    """Body of ``POST /actions/{id}/decision``; ``reason`` is mandatory (FR-6.4)."""

    decision: str
    decided_by: str
    reason: str
    as_of: str | None = None


class NoteIn(BaseModel):
    """Body of ``POST /internal/notes`` (agent-runner only; never an LLM tool)."""

    kind: str
    model: str
    note_markdown: str
    as_of: str | None = None
    breach_id: int | None = None
    limit_id: str | None = None
    subject_key: str | None = None
    ledger_watermark: str | None = None
    max_entry_id: int = 0
    price_snapshot_id: int | None = None
    structured: dict[str, Any] = {}
    tool_calls: list[Any] = []
    verification: dict[str, Any] = {}
    attempts: int = 1


INTERNAL_TOKEN_HEADER = "X-Internal-Token"


class ApiState:
    """Connections and read helpers shared by all endpoints."""

    def __init__(
        self,
        dsn: str,
        redis_url: str,
        run_id: str,
        limits_config: LimitsConfig | None = None,
        internal_token: str | None = None,
        news_loader: Any = None,
    ) -> None:
        self.dsn = read_only_dsn(dsn)
        self.redis_url = redis_url
        self.run_id = run_id.strip() if run_id and run_id.strip() else "live"
        self.redis = redis.Redis.from_url(
            redis_url, socket_connect_timeout=2, socket_timeout=2
        )
        self.limits_config = limits_config
        # The only write-enabled handle; see DecisionWriter (ADR-0004).
        self.decisions = DecisionWriter(dsn, self.run_id)
        # Insert-only agent_notes writer (POST /internal/notes; NFR-9).
        self.notes = NoteWriter(dsn, self.run_id)
        self.internal_token = internal_token
        self.news_loader = news_loader
        self.streams = StreamClient(redis_client=self.redis, run_id=self.run_id)

    def key(self, name: str) -> str:
        return scoped_key(name, self.run_id)

    @contextmanager
    def pg(self) -> Iterator[psycopg.Connection[Any]]:
        conn = psycopg.connect(self.dsn)
        set_json_loads(_loads_decimal, conn)
        try:
            yield conn
        finally:
            conn.rollback()
            conn.close()

    # -- px:last ----------------------------------------------------------------------

    def px_last(self) -> dict[str, dict[str, Any]]:
        raw = self.redis.hgetall(self.key(PX_LAST_KEY))
        out: dict[str, dict[str, Any]] = {}
        for k, v in raw.items():
            out[str(_decode(k))] = _loads_decimal(_decode(v))
        return dict(sorted(out.items()))

    def px_last_points(self, as_of: datetime | None = None) -> list[PricePoint]:
        points: list[PricePoint] = []
        for item in self.px_last().values():
            try:
                pt = PricePoint(
                    asset=item["asset"],
                    quote_asset=item["quote_asset"],
                    price=Decimal(str(item["price"])),
                    event_time=item["event_time"],
                    seq=int(item.get("seq", 0)),
                    source=str(item.get("source") or "px_last"),
                    is_derived=bool(item.get("is_derived", False)),
                )
            except (KeyError, ValueError, TypeError):
                continue
            if as_of is None or pt.event_time <= as_of:
                points.append(pt)
        return points

    # -- metric_snapshots -------------------------------------------------------------

    @staticmethod
    def _row(values: tuple[Any, ...]) -> dict[str, Any]:
        row = dict(zip(_METRIC_COLUMNS, values, strict=True))
        stale = sorted(row.get("stale_inputs") or [])
        row["stale_inputs"] = stale
        row["stale"] = bool(stale)
        return row

    def latest_metrics(self) -> dict[str, dict[str, Any]]:
        stmt = sql.SQL(
            """
            SELECT DISTINCT ON (m.kind)
                   m.id, m.run_id, m.as_of, m.kind, m.ledger_watermark, m.max_entry_id,
                   m.price_snapshot_id, encode(ps.content_hash, 'hex'), m.stale_inputs,
                   m.partial, m.payload, m.computed_at
            FROM metric_snapshots m
            LEFT JOIN price_snapshots ps ON ps.id = m.price_snapshot_id
            WHERE m.run_id = %s
            ORDER BY m.kind, m.as_of DESC
            """
        )
        with self.pg() as conn:
            try:
                rows = conn.execute(stmt, (self.run_id,)).fetchall()
            except psycopg.errors.UndefinedTable:
                return {}
        return {r[3]: self._row(r) for r in rows}

    def metric_history(
        self, kind: str, as_of: datetime | None, limit: int
    ) -> list[dict[str, Any]] | None:
        """Rows of `kind` with `as_of <= as_of` newest first; None if the kind is unknown."""
        with self.pg() as conn:
            try:
                exists = conn.execute(
                    "SELECT 1 FROM metric_snapshots WHERE run_id = %s AND kind = %s LIMIT 1",
                    (self.run_id, kind),
                ).fetchone()
            except psycopg.errors.UndefinedTable:
                return None
            if exists is None:
                return None
            where = sql.SQL(" WHERE m.run_id = %s AND m.kind = %s")
            params: list[Any] = [self.run_id, kind]
            if as_of is not None:
                where += sql.SQL(" AND m.as_of <= %s")
                params.append(as_of)
            stmt = _METRIC_SELECT + where + sql.SQL(" ORDER BY m.as_of DESC LIMIT %s")
            params.append(limit)
            rows = conn.execute(stmt, params).fetchall()
        return [self._row(r) for r in rows]

    def latest_metric(self, kind: str, as_of: datetime | None = None) -> dict[str, Any] | None:
        rows = self.metric_history(kind, as_of, 1)
        return rows[0] if rows else None

    # -- ledger ---------------------------------------------------------------------

    def ledger_watermark(self, conn: psycopg.Connection[Any]) -> dict[str, Any] | None:
        cols = ("stream_scope", "batch_seq", "watermark", "transfers_barrier",
                "trades_barrier", "max_entry_id", "updated_at")
        select = (
            "SELECT stream_scope, batch_seq, watermark, transfers_barrier, trades_barrier, "
            "max_entry_id, updated_at FROM ledger_watermarks "
        )
        row = conn.execute(select + "WHERE stream_scope = %s", (self.run_id,)).fetchone()
        if row is None:
            return None
        return dict(zip(cols, row, strict=True))

    def build_mtm(self, as_of: datetime | None) -> tuple[MarkToMarketEngine, datetime]:
        """In-memory MTM engine from PG ledger + prices (read-only), and its effective as_of."""
        engine = MarkToMarketEngine()
        if as_of is not None:
            engine.load_from_ledger(self.dsn, as_of=as_of)
            engine.load_prices_from_db(self.dsn, as_of=as_of)
            for pt in self.px_last_points(as_of):
                engine.record_price_point(pt)
            return engine, as_of
        engine.load_from_ledger(self.dsn, stream_scope=self.run_id)
        points = self.px_last_points()
        for pt in points:
            engine.record_price_point(pt)
        if engine.ledger_watermark is not None:
            effective = engine.ledger_watermark
        elif points:
            effective = max(p.event_time for p in points)
        else:
            effective = _now()
        return engine, effective

    # -- limits / breaches / actions (read-only) -----------------------------------

    def breach_history(
        self, as_of: datetime | None, limit: int, limit_id: str | None
    ) -> list[dict[str, Any]]:
        where = " WHERE run_id = %s"
        params: list[Any] = [self.run_id]
        if as_of is not None:
            where += " AND as_of <= %s"
            params.append(as_of)
        if limit_id is not None:
            where += " AND limit_id = %s"
            params.append(limit_id)
        with self.pg() as conn:
            try:
                rows = conn.execute(
                    BREACH_SELECT + where + " ORDER BY as_of DESC, limit_id LIMIT %s",
                    [*params, limit],
                ).fetchall()
            except psycopg.errors.UndefinedTable:
                return []
            ids = [int(r[0]) for r in rows]
            acts = conn.execute(
                ACTION_SELECT + " WHERE breach_id = ANY(%s) ORDER BY id", (ids,)
            ).fetchall() if ids else []
        by_breach: dict[int, list[ActionRecord]] = {}
        for a in acts:
            rec = ActionRecord.from_row(a)
            by_breach.setdefault(rec.breach_id, []).append(rec)
        return [
            BreachRecord.from_row(r, by_breach.get(int(r[0]), []), False).to_dict() for r in rows
        ]

    def actions(
        self, status: str | None, limit_id: str | None, limit: int
    ) -> list[dict[str, Any]]:
        where = " WHERE run_id = %s"
        params: list[Any] = [self.run_id]
        if status is not None:
            where += " AND status = %s"
            params.append(status)
        if limit_id is not None:
            where += " AND limit_id = %s"
            params.append(limit_id)
        with self.pg() as conn:
            try:
                rows = conn.execute(
                    ACTION_SELECT + where + " ORDER BY id DESC LIMIT %s", [*params, limit]
                ).fetchall()
            except psycopg.errors.UndefinedTable:
                return []
        return [ActionRecord.from_row(r).to_dict() for r in rows]

    def action(self, action_id: int) -> ActionRecord | None:
        with self.pg() as conn:
            try:
                row = conn.execute(
                    ACTION_SELECT + " WHERE id = %s AND run_id = %s", (action_id, self.run_id)
                ).fetchone()
            except psycopg.errors.UndefinedTable:
                return None
        return ActionRecord.from_row(row) if row else None

    def limits_view(self) -> list[dict[str, Any]]:
        """Current state per configured limit: colour/status from `limit_breaches` +
        `action_requests`, current value re-derived from the latest `metric_snapshots`."""
        cfg = self.limits_config
        if cfg is None:
            return []
        latest: dict[str, BreachRecord] = {}
        episode: dict[int, list[ActionRecord]] = {}
        with self.pg() as conn:
            try:
                rows = conn.execute(
                    "SELECT DISTINCT ON (limit_id) "
                    + BREACH_SELECT.removeprefix("SELECT ")
                    + " WHERE run_id = %s ORDER BY limit_id, as_of DESC",
                    (self.run_id,),
                ).fetchall()
                ids = [int(r[0]) for r in rows]
                acts = conn.execute(
                    ACTION_SELECT + " WHERE breach_id = ANY(%s) ORDER BY id", (ids,)
                ).fetchall() if ids else []
            except psycopg.errors.UndefinedTable:
                rows, acts = [], []
        for a in acts:
            rec = ActionRecord.from_row(a)
            episode.setdefault(rec.breach_id, []).append(rec)
        for r in rows:
            rec = BreachRecord.from_row(r, episode.get(int(r[0]), []), False)
            latest[rec.limit_id] = rec

        metric_rows = self.latest_metrics()
        stale_union: set[str] = set()
        newest: datetime | None = None
        for row in metric_rows.values():
            if newest is None or row["as_of"] > newest:
                newest = row["as_of"]
        for row in metric_rows.values():
            if row["as_of"] == newest:
                stale_union |= set(row["stale_inputs"])
        message = {
            "metrics": {k: v["payload"] for k, v in metric_rows.items()},
            "stale": bool(stale_union),
            "stale_inputs": sorted(stale_union),
        }

        out: list[dict[str, Any]] = []
        for spec in cfg.limits:
            rec = latest.get(spec.id)
            colour = rec.new_state if rec else "GREEN"
            actions = list(rec.actions) if rec else []
            current: dict[str, Any] | None = None
            if metric_rows:
                obs = observe(spec, message)
                if obs is not None and obs.present:
                    kinds = [k for k in spec.metric.kinds if k != MESSAGE_KIND]
                    current = {
                        "value": None if obs.value is None else str(obs.value),
                        "infinite": obs.infinite,
                        "stale": obs.stale,
                        "stale_inputs": sorted(obs.stale_inputs),
                        "as_of": max(
                            (metric_rows[k]["as_of"] for k in kinds), default=newest
                        ),
                    }
            out.append({
                **spec.to_dict(),
                "colour": colour,
                "status": derive_limit_status(colour, actions),
                "since": rec.as_of if rec else None,
                "evaluated": rec is not None,
                "last_breach": rec.to_dict() if rec else None,
                "pending_actions": [
                    a.to_dict() for a in actions if a.status == "PENDING_APPROVAL"
                ],
                "current": current,
            })
        return out

    def close(self) -> None:
        self.redis.close()


# --------------------------------------------------------------------------------------
# Health helpers
# --------------------------------------------------------------------------------------


def _group_info(state: ApiState) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for stream, expected in HEALTH_STREAMS.items():
        key = state.key(stream)
        try:
            length = int(state.redis.xlen(key))
            groups_raw = state.redis.xinfo_groups(key) if state.redis.exists(key) else []
        except redis.RedisError as exc:
            out[stream] = {"error": str(exc)}
            continue
        groups: dict[str, Any] = {}
        for g in groups_raw:
            g = {str(_decode(k)): _decode(v) for k, v in g.items()}
            name = str(g.get("name"))
            lag = g.get("lag")
            groups[name] = {
                "lag": int(lag) if lag is not None else None,
                "pending": int(g.get("pending") or 0),
                "consumers": int(g.get("consumers") or 0),
                "last_delivered_id": g.get("last-delivered-id"),
                "entries_read": (
                    int(g["entries-read"]) if g.get("entries-read") is not None else None
                ),
            }
        out[stream] = {
            "key": key,
            "length": length,
            "groups": groups,
            "missing_groups": sorted(set(expected) - set(groups)),
        }
    return out


def _dlq_info(state: ApiState) -> dict[str, Any]:
    key = state.key(STREAM_DLQ)
    length = int(state.redis.xlen(key))
    by_class: dict[str, int] = {}
    scanned = 0
    cursor = "-"
    while scanned < min(length, DLQ_SCAN_LIMIT):
        batch = state.redis.xrange(key, min=cursor, max="+", count=500)
        if not batch:
            break
        for _msg_id, fields in batch:
            fields = {str(_decode(k)): _decode(v) for k, v in fields.items()}
            cls = str(fields.get("dlq_class") or "unknown")
            by_class[cls] = by_class.get(cls, 0) + 1
            scanned += 1
        last = str(_decode(batch[-1][0]))
        cursor = "(" + last
        if len(batch) < 500:
            break
    return {
        "key": key,
        "length": length,
        "by_class": dict(sorted(by_class.items())),
        "by_class_truncated": length > scanned,
    }


# --------------------------------------------------------------------------------------
# App factory
# --------------------------------------------------------------------------------------


def create_app(
    dsn: str | None = None,
    redis_url: str | None = None,
    run_id: str = "live",
    limits_config_path: str | os.PathLike[str] | None = DEFAULT_LIMITS_CONFIG_PATH,
    internal_token: str | None = None,
    news_loader: Any = None,
    cors_origins: Sequence[str] | None = None,
) -> FastAPI:
    """Build the API bound to one PG database, one Redis and one `run_id` scope.

    ``internal_token`` (default env ``AGENT_INTERNAL_TOKEN``): when set,
    ``POST /internal/notes`` requires header ``X-Internal-Token``. ``news_loader`` overrides
    ``agent.news.load_news`` (tests).
    """
    limits_config = (
        load_limits_config(limits_config_path) if limits_config_path is not None else None
    )
    state = ApiState(
        dsn or DEFAULT_DSN, redis_url or DEFAULT_REDIS_URL, run_id, limits_config,
        internal_token=(internal_token if internal_token is not None
                        else os.getenv("AGENT_INTERNAL_TOKEN")) or None,
        news_loader=news_loader,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> Any:
        try:
            yield
        finally:
            state.close()

    app = FastAPI(
        title="DemoBorsa Risk API",
        version="0.5.0",
        default_response_class=DecimalJSONResponse,
        lifespan=lifespan,
    )
    app.state.api = state
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolve_cors_origins(cors_origins),
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "Last-Event-ID", "X-Internal-Token"],
        expose_headers=["Last-Event-ID"],
    )

    def st(request: Request) -> ApiState:
        return request.app.state.api  # type: ignore[no-any-return]

    # -- /health (NFR-12) -----------------------------------------------------------

    @app.get("/health")
    def health(request: Request) -> DecimalJSONResponse:
        s = st(request)
        now = _now()
        body: dict[str, Any] = {"run_id": s.run_id, "checked_at": now}

        pg_ok = False
        watermark: dict[str, Any] | None = None
        latest_metric_as_of: datetime | None = None
        try:
            with s.pg() as conn:
                conn.execute("SELECT 1").fetchone()
                pg_ok = True
                watermark = s.ledger_watermark(conn)
                try:
                    row = conn.execute(
                        "SELECT MAX(as_of) FROM metric_snapshots WHERE run_id = %s",
                        (s.run_id,),
                    ).fetchone()
                    latest_metric_as_of = row[0] if row else None
                except psycopg.errors.UndefinedTable:
                    latest_metric_as_of = None
            body["postgres"] = {"ok": True}
        except psycopg.Error as exc:
            body["postgres"] = {"ok": False, "error": str(exc).strip()}

        wm_time: datetime | None = watermark["watermark"] if watermark else None
        body["ledger"] = {
            "watermark": watermark,
            "watermark_age_seconds": _seconds(now - wm_time) if wm_time else None,
        }
        body["metrics"] = {
            "latest_as_of": latest_metric_as_of,
            # risk-engine lag in event time: ledger watermark - last computed epoch
            "watermark_gap_seconds": (
                _seconds(wm_time - latest_metric_as_of)
                if wm_time is not None and latest_metric_as_of is not None
                else None
            ),
        }

        redis_ok = False
        try:
            s.redis.ping()
            redis_ok = True
            prices: dict[str, Any] = {}
            oldest: datetime | None = None
            for pair, item in s.px_last().items():
                try:
                    et = parse_aware_utc(item["event_time"], "event_time")
                except (KeyError, ValueError, TypeError):
                    prices[pair] = {"event_time": None, "error": "unparseable"}
                    continue
                oldest = et if oldest is None or et < oldest else oldest
                prices[pair] = {
                    "event_time": et,
                    "age_seconds": _seconds(now - et),
                    "age_vs_watermark_seconds": _seconds(wm_time - et) if wm_time else None,
                }
            body["redis"] = {"ok": True}
            body["prices"] = {
                "key": s.key(PX_LAST_KEY),
                "pairs": prices,
                "oldest_event_time": oldest,
                "max_age_seconds": _seconds(now - oldest) if oldest else None,
                "max_age_vs_watermark_seconds": (
                    _seconds(wm_time - oldest) if oldest and wm_time else None
                ),
            }
            body["streams"] = _group_info(s)
            body["dlq"] = _dlq_info(s)
        except redis.RedisError as exc:
            body["redis"] = {"ok": False, "error": str(exc)}
            body.setdefault("prices", None)
            body.setdefault("streams", None)
            body.setdefault("dlq", None)

        ok = pg_ok and redis_ok
        body["status"] = "ok" if ok else "degraded"
        return DecimalJSONResponse(body, status_code=200 if ok else 503)

    # -- prices ---------------------------------------------------------------------

    @app.get("/prices/latest")
    def prices_latest(request: Request) -> DecimalJSONResponse:
        s = st(request)
        try:
            prices = s.px_last()
        except redis.RedisError as exc:
            raise HTTPException(status_code=503, detail=f"redis unavailable: {exc}") from exc
        return _ok({"run_id": s.run_id, "key": s.key(PX_LAST_KEY), "prices": prices})

    # -- metrics --------------------------------------------------------------------

    @app.get("/metrics/latest")
    def metrics_latest(request: Request) -> DecimalJSONResponse:
        s = st(request)
        metrics = s.latest_metrics()
        return _ok({"run_id": s.run_id, "kinds": sorted(metrics), "metrics": metrics})

    @app.get("/metrics/{kind}")
    def metrics_kind(
        request: Request,
        kind: str,
        as_of: str | None = Query(default=None, description="ISO-8601 with offset"),
        limit: int = Query(default=100, ge=1, le=MAX_HISTORY_LIMIT),
    ) -> DecimalJSONResponse:
        s = st(request)
        target = _parse_as_of(as_of)
        items = s.metric_history(kind, target, limit)
        if items is None:
            raise HTTPException(status_code=404, detail=f"unknown metric kind {kind!r}")
        return _ok({
            "run_id": s.run_id,
            "kind": kind,
            "as_of": target,
            "limit": limit,
            "items": items,
        })

    # -- risk views -----------------------------------------------------------------

    @app.get("/risk/market")
    def risk_market(request: Request, as_of: str | None = None) -> DecimalJSONResponse:
        s = st(request)
        target = _parse_as_of(as_of)
        nop = s.latest_metric(KIND_NET_OPEN_POSITION, target)
        mkt = s.latest_metric(KIND_MARKET_RISK, target)
        body: dict[str, Any] = {
            "run_id": s.run_id,
            "as_of": target,
            "net_open_position": nop,
            "market_risk": mkt,
            "source": "metric_snapshots",
        }
        if nop is None:
            from risk.market import net_open_positions

            engine, effective = s.build_mtm(target)
            snap = engine.compute_valuation(effective)
            body["net_open_position"] = {
                "source": "on_demand",
                "as_of": effective,
                "payload": net_open_positions(snap).to_dict(),
                "stale_inputs": sorted(snap.stale_inputs),
                "stale": bool(snap.stale_inputs),
                "partial": snap.partial,
            }
            body["source"] = "mixed" if mkt is not None else "on_demand"
        return _ok(body)

    @app.get("/risk/liquidity")
    def risk_liquidity(
        request: Request,
        as_of: str | None = None,
        source: str = Query(default="auto", pattern="^(auto|on_demand)$"),
    ) -> DecimalJSONResponse:
        s = st(request)
        target = _parse_as_of(as_of)
        if source == "auto":
            row = s.latest_metric(KIND_LCR, target)
            if row is not None:
                return _ok({"run_id": s.run_id, "source": "metric_snapshots", **row})

        from risk.liquidity import compute_lcr, fetch_open_transfers

        engine, effective = s.build_mtm(target)
        snap = engine.compute_valuation(effective)
        with s.pg() as conn:
            transfers = fetch_open_transfers(conn, effective)
        result = compute_lcr(engine.get_account_balances(), snap, open_transfers=transfers)
        return _ok({
            "run_id": s.run_id,
            "source": "on_demand",
            "as_of": effective,
            "kind": KIND_LCR,
            "ledger_watermark": snap.ledger_watermark,
            "max_entry_id": snap.max_entry_id,
            "price_snapshot_id": None,
            "stale_inputs": sorted(result.stale_inputs),
            "stale": result.stale,
            "partial": result.partial,
            "payload": result.to_dict(),
        })

    @app.get("/risk/counterparty")
    def risk_counterparty(
        request: Request,
        as_of: str | None = None,
        source: str = Query(default="auto", pattern="^(auto|on_demand)$"),
    ) -> DecimalJSONResponse:
        s = st(request)
        target = _parse_as_of(as_of)
        if source == "auto":
            row = s.latest_metric(KIND_COUNTERPARTY, target)
            if row is not None and (target is None or row["as_of"] == target):
                return _ok({"run_id": s.run_id, "source": "metric_snapshots", **row})

        from risk.counterparty import compute_counterparty_exposure

        engine, effective = s.build_mtm(target)
        snap = engine.compute_valuation(effective)
        categories = {code: meta.category for code, meta in engine.account_meta().items()}
        report = compute_counterparty_exposure(
            engine.get_account_balances(), snap, account_categories=categories
        )
        return _ok({
            "run_id": s.run_id,
            "source": "on_demand",
            "as_of": effective,
            "kind": KIND_COUNTERPARTY,
            "ledger_watermark": snap.ledger_watermark,
            "max_entry_id": snap.max_entry_id,
            "price_snapshot_id": None,
            "stale_inputs": sorted(report.stale_inputs),
            "stale": report.stale,
            "partial": report.partial,
            "payload": report.to_dict(),
        })

    def _open_transfers(s: ApiState, effective: datetime) -> list[Any]:
        from risk.liquidity import fetch_open_transfers

        with s.pg() as conn:
            try:
                return fetch_open_transfers(conn, effective)
            except psycopg.errors.UndefinedTable:
                return []

    @app.get("/risk/stress")
    def risk_stress(
        request: Request,
        as_of: str | None = None,
        source: str = Query(default="auto", pattern="^(auto|on_demand)$"),
    ) -> DecimalJSONResponse:
        s = st(request)
        target = _parse_as_of(as_of)
        if source == "auto":
            row = s.latest_metric(KIND_STRESS, target)
            if row is not None and (target is None or row["as_of"] == target):
                return _ok({"run_id": s.run_id, "source": "metric_snapshots", **row})

        from risk.stress import load_stress_config, run_stress

        engine, effective = s.build_mtm(target)
        snap = engine.compute_valuation(effective)
        report = run_stress(
            engine.get_account_balances(), snap,
            open_transfers=_open_transfers(s, effective), config=load_stress_config(),
        )
        return _ok({
            "run_id": s.run_id,
            "source": "on_demand",
            "as_of": effective,
            "kind": KIND_STRESS,
            "ledger_watermark": snap.ledger_watermark,
            "max_entry_id": snap.max_entry_id,
            "price_snapshot_id": None,
            "stale_inputs": sorted(report.stale_inputs),
            "stale": report.stale,
            "partial": report.partial,
            "payload": report.to_dict(),
        })

    @app.get("/transfers/in-transit")
    def transfers_in_transit(request: Request, as_of: str | None = None) -> DecimalJSONResponse:
        from risk.liquidity import detect_overdue

        s = st(request)
        target = _parse_as_of(as_of)
        engine, effective = s.build_mtm(target)
        snap = engine.compute_valuation(effective)
        transfers = _open_transfers(s, effective)
        overdue_report = detect_overdue(transfers, effective)
        items: list[dict[str, Any]] = []
        total = Decimal(0)
        total_overdue = Decimal(0)
        for tr in transfers:
            if tr.initiated_at > effective:
                continue
            if tr.asset == "TRY":
                price: Decimal | None = Decimal(1)
            else:
                av = snap.by_asset.get(tr.asset)
                price = av.price_try if av is not None and av.price_try > 0 else None
            value = tr.amount * price if price is not None else None
            is_overdue = effective > tr.expected_by
            if value is not None:
                total += value
                if is_overdue:
                    total_overdue += value
            items.append({
                "transfer_id": tr.correlation_id,
                "from_account": tr.source_account_code,
                "to_account": tr.dest_account_code,
                "in_transit_account": tr.in_transit_account_code,
                "asset": tr.asset,
                "amount": tr.amount,
                "value_try": value,
                "initiated_at": tr.initiated_at,
                "expected_by": tr.expected_by,
                "risk_owner": tr.counterparty_ref,
                "status": "OVERDUE" if is_overdue else "IN_TRANSIT",
                "overdue_seconds": (
                    max(0, int((effective - tr.expected_by).total_seconds()))
                    if is_overdue else 0
                ),
            })
        return _ok({
            "run_id": s.run_id,
            "as_of": effective,
            "open_count": len(items),
            "overdue_count": len(overdue_report.overdue),
            "total_in_transit_try": total,
            "total_overdue_try": total_overdue,
            "frozen_counterparties": sorted(overdue_report.frozen_counterparties),
            "items": items,
        })

    @app.get("/stream")
    async def stream(
        request: Request,
        last_event_id: str | None = Query(default=None),
        max_events: int | None = Query(default=None, ge=1, le=1000),
        timeout_seconds: float | None = Query(default=None, gt=0, le=300),
        keepalive_seconds: float = Query(default=15.0, ge=0.2, le=120.0),
    ) -> Any:
        from api.sse import stream_response

        return stream_response(
            state=st(request),
            request=request,
            last_event_id=request.headers.get("last-event-id") or last_event_id,
            max_events=max_events,
            timeout_seconds=timeout_seconds,
            keepalive_seconds=keepalive_seconds,
        )

    @app.get("/balance-sheet")
    def balance_sheet(
        request: Request,
        as_of: str | None = None,
        source: str = Query(default="auto", pattern="^(auto|on_demand)$"),
    ) -> DecimalJSONResponse:
        s = st(request)
        target = _parse_as_of(as_of)
        if source == "auto":
            row = s.latest_metric(KIND_VALUATION, target)
            if row is not None and (target is None or row["as_of"] == target):
                return _ok({"run_id": s.run_id, "source": "metric_snapshots", **row})
        engine, effective = s.build_mtm(target)
        snap = engine.compute_valuation(effective)
        payload = snap.to_dict()
        return _ok({
            "run_id": s.run_id,
            "source": "on_demand",
            "as_of": effective,
            "kind": KIND_VALUATION,
            "ledger_watermark": snap.ledger_watermark,
            "max_entry_id": snap.max_entry_id,
            "price_snapshot_id": None,
            "stale_inputs": sorted(snap.stale_inputs),
            "stale": bool(snap.stale_inputs),
            "partial": snap.partial,
            "payload": payload,
        })

    # -- limits, breaches, actions (FR-6, ADR-0004) ---------------------------------

    @app.get("/limits")
    def limits_current(request: Request) -> DecimalJSONResponse:
        s = st(request)
        items = s.limits_view()
        return _ok({
            "run_id": s.run_id,
            "version": s.limits_config.version if s.limits_config else None,
            "limits": items,
        })

    @app.get("/breaches")
    def breaches(
        request: Request,
        as_of: str | None = Query(default=None, description="ISO-8601 with offset"),
        limit: int = Query(default=100, ge=1, le=MAX_HISTORY_LIMIT),
        limit_id: str | None = Query(default=None),
    ) -> DecimalJSONResponse:
        s = st(request)
        target = _parse_as_of(as_of)
        items = s.breach_history(target, limit, limit_id)
        return _ok({
            "run_id": s.run_id, "as_of": target, "limit": limit, "limit_id": limit_id,
            "items": items,
        })

    @app.get("/actions")
    def actions(
        request: Request,
        status: str | None = Query(default=None),
        limit_id: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=MAX_HISTORY_LIMIT),
    ) -> DecimalJSONResponse:
        s = st(request)
        if status is not None and status not in ACTION_STATUSES:
            raise HTTPException(
                status_code=422, detail=f"status must be one of {list(ACTION_STATUSES)}"
            )
        return _ok({
            "run_id": s.run_id, "status": status, "limit_id": limit_id,
            "items": s.actions(status, limit_id, limit),
        })

    @app.get("/actions/{action_id}")
    def action_detail(request: Request, action_id: int) -> DecimalJSONResponse:
        s = st(request)
        rec = s.action(action_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"unknown action {action_id}")
        return _ok({"run_id": s.run_id, **rec.to_dict()})

    @app.post("/actions/{action_id}/decision")
    def action_decision(
        request: Request, action_id: int, body: DecisionIn
    ) -> DecimalJSONResponse:
        """Human approve/reject (FR-6.4). Writes only the decision fields, then `approvals`."""
        s = st(request)
        decision = body.decision.strip().lower()
        decided_by = body.decided_by.strip()
        reason = body.reason.strip()
        if decision not in ("approve", "reject"):
            raise HTTPException(status_code=422, detail="decision must be approve|reject")
        if not decided_by:
            raise HTTPException(status_code=422, detail="decided_by is required")
        if not reason:
            raise HTTPException(status_code=422, detail="reason is required")
        decision_as_of = _parse_as_of(body.as_of)

        existing = s.action(action_id)
        if existing is None:
            raise HTTPException(status_code=404, detail=f"unknown action {action_id}")
        decided_at = _now()
        rec = s.decisions.decide(
            action_id,
            decision=decision,
            decided_by=decided_by,
            reason=reason,
            decided_at=decided_at,
            decision_as_of=decision_as_of,
        )
        if rec is None:
            current = s.action(action_id) or existing
            if not current.requires_approval:
                msg = "action does not require approval (automatic alert)"
            elif current.decision is not None:
                msg = f"already decided: {current.decision} by {current.decided_by}"
            else:
                msg = f"action is {current.status}; no decision possible"
            raise HTTPException(
                status_code=409,
                detail={"error": msg, "status": current.status, "decision": current.decision},
            )

        published = True
        message_id: str | None = None
        try:
            message_id = s.streams.publish(
                STREAM_APPROVALS,
                EventEnvelope(
                    event_id=f"approval:{s.run_id}:{rec.id}",
                    event_type="action_decision",
                    event_time=rec.decision_as_of or rec.as_of,
                    source="api",
                    seq=int(rec.id),
                    correlation_id=f"breach-id:{rec.breach_id}",
                    run_id=s.run_id,
                    payload={
                        "action_request_id": rec.id,
                        "limit_id": rec.limit_id,
                        "action_type": rec.action_type,
                        "decision": rec.decision,
                        "decided_by": rec.decided_by,
                        "decided_at": rec.decided_at.isoformat() if rec.decided_at else None,
                        "reason": rec.reason,
                        "decision_as_of": (
                            rec.decision_as_of.isoformat() if rec.decision_as_of else None
                        ),
                    },
                ),
            )
        except redis.RedisError:
            # PG already holds the decision; limit-engine reconciles decided-but-pending
            # rows from PG on start (NFR-7), so the decision is not lost.
            published = False
        return _ok({
            "run_id": s.run_id,
            "action": rec.to_dict(),
            "published": published,
            "approvals_message_id": message_id,
        })

    # -- AI agent read-only tools (FR-7.1, NFR-9, ADR-0007) ------------------------
    # The LLM's ONLY tools. GET-only, read-only PG sessions, bounded by `as_of`.

    @app.get("/agent/tools/exposure")
    def agent_tool_exposure(
        request: Request, as_of: str | None = Query(default=None)
    ) -> DecimalJSONResponse:
        s = st(request)
        return _ok(agent_tools.exposure_view(s, _parse_as_of(as_of)))

    @app.get("/agent/tools/limit_breach")
    def agent_tool_limit_breach(
        request: Request,
        breach_id: int | None = Query(default=None),
        limit_id: str | None = Query(default=None),
        as_of: str | None = Query(default=None),
    ) -> DecimalJSONResponse:
        s = st(request)
        if (breach_id is None) == (limit_id is None):
            raise HTTPException(status_code=422, detail="give exactly one of breach_id, limit_id")
        target = _parse_as_of(as_of)
        body = agent_tools.limit_breach_view(
            s, breach_id=breach_id, limit_id=limit_id, target=target
        )
        if body is None:
            raise HTTPException(status_code=404, detail="no breach known at as_of")
        return _ok(body)

    @app.get("/agent/tools/price_history")
    def agent_tool_price_history(
        request: Request,
        asset: str = Query(min_length=1, max_length=20),
        start: str | None = Query(default=None),
        end: str | None = Query(default=None),
        as_of: str | None = Query(default=None),
        interval: str = Query(default="1h"),
    ) -> DecimalJSONResponse:
        s = st(request)
        if interval not in agent_tools.INTERVALS:
            raise HTTPException(
                status_code=422, detail=f"interval must be one of {list(agent_tools.INTERVALS)}"
            )
        cap = _parse_as_of(as_of)
        end_t = _parse_as_of(end) or cap or _now()
        if cap is not None and end_t > cap:
            end_t = cap  # no look-ahead past as_of
        start_t = _parse_as_of(start) or end_t - timedelta(hours=24)
        if start_t > end_t:
            raise HTTPException(status_code=422, detail="start must be <= end")
        return _ok(agent_tools.price_history_view(
            s, asset=asset, start=start_t, end=end_t, interval=interval
        ))

    @app.get("/agent/tools/news")
    def agent_tool_news(
        request: Request,
        as_of: str | None = Query(default=None),
        window_hours: int = Query(default=48, ge=1, le=24 * 30),
    ) -> DecimalJSONResponse:
        s = st(request)
        target = _parse_as_of(as_of) or _now()
        return _ok(agent_tools.news_view(
            s, as_of=target, window_hours=window_hours, loader=s.news_loader
        ))

    # -- agent notes (FR-7.2..7.4, NFR-8) ------------------------------------------

    @app.post("/internal/notes")
    def internal_notes(request: Request, body: NoteIn) -> DecimalJSONResponse:
        """agent-runner's note sink (NOT an LLM tool). Insert-only, idempotent."""
        s = st(request)
        if s.internal_token is not None and (
            request.headers.get(INTERNAL_TOKEN_HEADER) != s.internal_token
        ):
            raise HTTPException(status_code=403, detail="internal endpoint")
        if body.kind not in NOTE_KINDS:
            raise HTTPException(status_code=422, detail=f"kind must be one of {list(NOTE_KINDS)}")
        if not body.note_markdown.strip() or not body.model.strip():
            raise HTTPException(status_code=422, detail="note_markdown and model are required")
        if body.attempts < 1:
            raise HTTPException(status_code=422, detail="attempts must be >= 1")
        as_of = _parse_as_of(body.as_of)
        limit_id = body.limit_id
        watermark = _parse_as_of(body.ledger_watermark)
        max_entry_id = body.max_entry_id
        price_snapshot_id = body.price_snapshot_id
        if body.kind == "breach_note":
            if body.breach_id is None:
                raise HTTPException(status_code=422, detail="breach_note requires breach_id")
            # Audit references come from the breach row itself, not from the caller (NFR-8).
            with s.pg() as conn:
                try:
                    row = conn.execute(
                        "SELECT limit_id, as_of, ledger_watermark, max_entry_id, "
                        "price_snapshot_id FROM limit_breaches WHERE id = %s AND run_id = %s",
                        (body.breach_id, s.run_id),
                    ).fetchone()
                except psycopg.errors.UndefinedTable:
                    row = None
            if row is None:
                raise HTTPException(status_code=404, detail=f"unknown breach {body.breach_id}")
            limit_id, as_of, watermark, max_entry_id, price_snapshot_id = row
        elif as_of is None:
            raise HTTPException(status_code=422, detail="as_of is required")
        key = subject_key_for(body.kind, breach_id=body.breach_id, as_of=as_of,
                              subject_key=body.subject_key)
        rec = s.notes.insert(
            kind=body.kind, subject_key=key, breach_id=body.breach_id, limit_id=limit_id,
            as_of=as_of, ledger_watermark=watermark, max_entry_id=int(max_entry_id or 0),
            price_snapshot_id=price_snapshot_id, model=body.model.strip(),
            note_markdown=body.note_markdown, structured=body.structured,
            tool_calls=body.tool_calls, verification=body.verification,
            attempts=body.attempts,
        )
        created = rec is not None
        if rec is None:
            with s.pg() as conn:
                row = conn.execute(
                    NOTE_SELECT + " WHERE run_id = %s AND kind = %s AND subject_key = %s",
                    (s.run_id, body.kind, key),
                ).fetchone()
            rec = NoteRecord.from_row(row)
        return _ok({"created": created, "note": rec.to_dict(include_tool_calls=False)},
                   status_code=201 if created else 200)

    @app.get("/notes")
    def notes_list(
        request: Request,
        kind: str | None = Query(default=None),
        breach_id: int | None = Query(default=None),
        verified: bool | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=MAX_HISTORY_LIMIT),
    ) -> DecimalJSONResponse:
        s = st(request)
        if kind is not None and kind not in NOTE_KINDS:
            raise HTTPException(status_code=422, detail=f"kind must be one of {list(NOTE_KINDS)}")
        where = " WHERE run_id = %s"
        params: list[Any] = [s.run_id]
        if kind is not None:
            where += " AND kind = %s"
            params.append(kind)
        if breach_id is not None:
            where += " AND breach_id = %s"
            params.append(breach_id)
        if verified is not None:
            where += " AND verification_passed = %s"
            params.append(verified)
        with s.pg() as conn:
            try:
                rows = conn.execute(
                    NOTE_SELECT + where + " ORDER BY as_of DESC, id DESC LIMIT %s",
                    [*params, limit],
                ).fetchall()
            except psycopg.errors.UndefinedTable:
                rows = []
        return _ok({
            "run_id": s.run_id, "kind": kind, "limit": limit,
            "items": [NoteRecord.from_row(r).to_dict(include_tool_calls=False) for r in rows],
        })

    @app.get("/notes/{note_id}")
    def note_detail(request: Request, note_id: int) -> DecimalJSONResponse:
        s = st(request)
        with s.pg() as conn:
            try:
                row = conn.execute(NOTE_SELECT + " WHERE id = %s AND run_id = %s",
                                   (note_id, s.run_id)).fetchone()
            except psycopg.errors.UndefinedTable:
                row = None
        if row is None:
            raise HTTPException(status_code=404, detail=f"unknown note {note_id}")
        return _ok({"run_id": s.run_id, **NoteRecord.from_row(row).to_dict()})

    return app
