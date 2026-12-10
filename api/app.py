"""Read-only FastAPI application (`api` process, SYSTEM_DESIGN §2.2, FR-8.1, NFR-12).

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
from collections.abc import Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from functools import partial
from typing import Any

import psycopg
import redis
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.types.json import set_json_loads

from events.envelope import parse_aware_utc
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
    scoped_key,
)
from valuation.models import PricePoint
from valuation.mtm import MarkToMarketEngine

DEFAULT_DSN = os.getenv("DATABASE_URL", "postgresql://risk:riskpass@localhost:5432/demoborsa_risk")
DEFAULT_REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

# Metric kinds written by risk-engine (risk/engine.py providers).
KIND_VALUATION = "valuation"
KIND_NET_OPEN_POSITION = "net_open_position"
KIND_MARKET_RISK = "market_risk"
KIND_LCR = "lcr"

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


def _decode(v: Any) -> Any:
    return v.decode("utf-8") if isinstance(v, (bytes, bytearray)) else v


# --------------------------------------------------------------------------------------
# Application state / data access
# --------------------------------------------------------------------------------------


class ApiState:
    """Connections and read helpers shared by all endpoints."""

    def __init__(self, dsn: str, redis_url: str, run_id: str) -> None:
        self.dsn = read_only_dsn(dsn)
        self.redis_url = redis_url
        self.run_id = run_id.strip() if run_id and run_id.strip() else "live"
        self.redis = redis.Redis.from_url(
            redis_url, socket_connect_timeout=2, socket_timeout=2
        )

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
) -> FastAPI:
    """Build the read-only API bound to one PG database, one Redis and one `run_id` scope."""
    state = ApiState(dsn or DEFAULT_DSN, redis_url or DEFAULT_REDIS_URL, run_id)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> Any:
        try:
            yield
        finally:
            state.close()

    app = FastAPI(
        title="DemoBorsa Risk API",
        version="0.4.0",
        default_response_class=DecimalJSONResponse,
        lifespan=lifespan,
    )
    app.state.api = state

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

    return app
