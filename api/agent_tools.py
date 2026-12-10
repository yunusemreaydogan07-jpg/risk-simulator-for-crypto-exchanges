"""Read-only views behind the AI agent's tools (Hafta 7; FR-7.1, NFR-8, NFR-9; ADR-0007).

``GET /agent/tools/{exposure,limit_breach,price_history,news}`` are the ONLY data sources
the LLM can reach (through agent-runner's HTTP tool handlers). They are plain reads over
the api's read-only PostgreSQL sessions. Rules shared by every view:

* **No look-ahead:** every query is bounded by ``as_of`` (``metric_snapshots.as_of <=``,
  ``limit_breaches.as_of <=``, ``price.t <= end <= as_of``, ``news.published_at <=``). An
  action's later status/decision is masked back to its initial state if it happened after
  ``as_of`` — so a replayed note only sees what was knowable at the breach.
* **Staleness is explicit:** each response carries ``as_of``, ``stale`` and
  ``stale_inputs``; each section carries its own metric ``as_of`` and ``lag_seconds``.
* **Numbers are pre-computed here** (ratios, % changes, top-N), so the note can quote them
  verbatim; the agent's number verification only accepts numbers present in these outputs.
* Decimals stay strings (ADR-0003); ratios are quantized for readability.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

import psycopg

from limits.store import ACTION_SELECT, BREACH_SELECT, ActionRecord, BreachRecord

if TYPE_CHECKING:  # pragma: no cover
    from api.app import ApiState

RATIO_Q = Decimal("0.000001")
PCT_Q = Decimal("0.01")
INTERVALS: dict[str, int | None] = {
    "raw": None, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400,
}
MAX_PRICE_POINTS = 500
TOP_COUNTERPARTIES = 5
BREACH_HISTORY = 5
PRICE_STALE_AFTER = timedelta(hours=1)


def _dec(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _ratio(num: Any, den: Any) -> str | None:
    n, d = _dec(num), _dec(den)
    if n is None or d is None or d == 0:
        return None
    return str((n / d).quantize(RATIO_Q))


def _pct_change(new: Decimal, old: Decimal) -> str | None:
    if old == 0:
        return None
    return str(((new / old - 1) * 100).quantize(PCT_Q))


def _seconds(delta: timedelta) -> str:
    return str(Decimal(str(delta.total_seconds())))


def _section(row: Mapping[str, Any], target: datetime | None,
             body: dict[str, Any]) -> dict[str, Any]:
    out = {
        "as_of": row.get("as_of"),
        "lag_seconds": (_seconds(target - row["as_of"])
                        if target is not None and row.get("as_of") is not None else None),
        "source": row.get("source", "metric_snapshots"),
        "stale": bool(row.get("stale_inputs")),
        "stale_inputs": list(row.get("stale_inputs") or []),
        "partial": bool(row.get("partial", False)),
        "price_snapshot_id": row.get("price_snapshot_id"),
        "ledger_watermark": row.get("ledger_watermark"),
    }
    out.update(body)
    return out


def _scalars(payload: Mapping[str, Any], *, max_list: int = 10) -> dict[str, Any]:
    """Top-level scalar fields (and short lists of scalars/dicts) of a metric payload."""
    out: dict[str, Any] = {}
    for k, v in payload.items():
        if isinstance(v, (str, int, bool)) or v is None or isinstance(v, Decimal):
            out[k] = v
        elif isinstance(v, list) and len(v) <= max_list:
            out[k] = v
    return out


# --------------------------------------------------------------------------------------
# get_exposure
# --------------------------------------------------------------------------------------


def _balance_sheet(p: Mapping[str, Any]) -> dict[str, Any]:
    by_asset = {}
    for asset, a in (p.get("by_asset") or {}).items():
        by_asset[asset] = {k: a.get(k) for k in (
            "price_try", "assets_try", "liabilities_try", "house_equity_try",
            "net_open_position_qty", "net_open_position_try", "stale",
        )}
    return {
        "total_assets_try": p.get("total_assets_try"),
        "customer_liabilities_try": p.get("customer_liabilities_try"),
        "house_equity_try": p.get("house_equity_try"),
        "equity_to_total_assets": _ratio(p.get("house_equity_try"), p.get("total_assets_try")),
        "reserve_ratio": _ratio(p.get("total_assets_try"), p.get("customer_liabilities_try")),
        "by_location": p.get("by_location") or {},
        "by_asset": by_asset,
    }


def _counterparty(p: Mapping[str, Any]) -> dict[str, Any]:
    cps = p.get("counterparties") or {}
    ranked = sorted(cps.items(), key=lambda kv: _dec(kv[1].get("exposure_try")) or Decimal(0),
                    reverse=True)
    top = [
        {"counterparty": name, **{k: c.get(k) for k in (
            "category", "exposure_try", "in_transit_try", "exposure_to_equity",
            "share_of_total_assets", "share_of_counterparty_exposure", "by_asset", "stale",
        )}}
        for name, c in ranked[:TOP_COUNTERPARTIES]
    ]
    return {
        **{k: p.get(k) for k in (
            "total_counterparty_exposure_try", "counterparty_share_of_total_assets",
            "max_exposure_counterparty", "max_exposure_try", "max_exposure_to_equity",
            "max_share_of_total_assets", "hhi", "hhi_points", "house_equity_try",
            "total_assets_try",
        )},
        "counterparty_count": len(cps),
        "top_counterparties": top,
    }


def _net_open_position(p: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "positions": {
            a: {k: pos.get(k) for k in ("qty", "price_try", "exposure_try", "direction")}
            for a, pos in (p.get("positions") or {}).items()
        },
        **{k: p.get(k) for k in (
            "net_exposure_try", "gross_long_try", "gross_short_try", "gross_exposure_try",
        )},
    }


def _stress(p: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("worst_scenario", "worst_loss_try", "worst_loss_to_equity", "worst_full_scenario",
            "worst_full_loss_try", "worst_full_loss_to_equity", "insolvent_scenarios",
            "frozen_counterparties", "signals", "lcr_base", "house_equity_try")
    return {k: p.get(k) for k in keys if k in p}


def exposure_view(s: ApiState, target: datetime | None) -> dict[str, Any]:
    sections: dict[str, Any] = {}
    missing: list[str] = []
    builders = (
        ("balance_sheet", "valuation", _balance_sheet),
        ("counterparty", "counterparty", _counterparty),
        ("net_open_position", "net_open_position", _net_open_position),
        ("liquidity", "lcr", _scalars),
        ("stress", "stress", _stress),
    )
    for name, kind, fn in builders:
        row = s.latest_metric(kind, target)
        if row is None:
            missing.append(name)
            continue
        sections[name] = _section(row, target, fn(row["payload"] or {}))

    if "balance_sheet" not in sections:
        # No risk-engine snapshot yet: value the ledger on demand (same as /balance-sheet).
        engine, effective = s.build_mtm(target)
        snap = engine.compute_valuation(effective)
        d = snap.to_dict()
        row = {"as_of": effective, "source": "on_demand", "stale_inputs": sorted(snap.stale_inputs),
               "partial": snap.partial, "ledger_watermark": snap.ledger_watermark}
        sections["balance_sheet"] = _section(row, target, _balance_sheet(d))
        missing.remove("balance_sheet")

    stale_inputs = sorted({i for sec in sections.values() for i in sec["stale_inputs"]})
    effective = target or max((sec["as_of"] for sec in sections.values() if sec["as_of"]),
                              default=None)
    return {
        "tool": "get_exposure",
        "run_id": s.run_id,
        "as_of": effective,
        "stale": bool(stale_inputs),
        "stale_inputs": stale_inputs,
        "missing_sections": missing,
        "sections": sections,
    }


# --------------------------------------------------------------------------------------
# get_limit_breach
# --------------------------------------------------------------------------------------


def _mask_action(a: dict[str, Any], rec: ActionRecord, target: datetime | None) -> dict[str, Any]:
    """Hide status/decision changes that happened after `target` (no look-ahead)."""
    if target is None:
        return a
    out = dict(a)
    if rec.status_as_of > target:
        out["status"] = "PENDING_APPROVAL" if rec.requires_approval else "NOTIFIED"
        out["status_as_of"] = rec.as_of.isoformat()
        out["resolution_note"] = None
    decided_as_of = rec.decision_as_of or rec.decided_at
    if rec.decision is not None and (decided_as_of is None or decided_as_of > target):
        for k in ("decision", "decided_by", "decided_at", "reason", "decision_as_of"):
            out[k] = None
    return out


def limit_breach_view(
    s: ApiState, *, breach_id: int | None, limit_id: str | None, target: datetime | None
) -> dict[str, Any] | None:
    with s.pg() as conn:
        try:
            if breach_id is not None:
                row = conn.execute(BREACH_SELECT + " WHERE id = %s AND run_id = %s",
                                   (breach_id, s.run_id)).fetchone()
                if row is not None and target is not None and row[2] > target:
                    row = None  # breach not yet known at `as_of`
            else:
                q = BREACH_SELECT + " WHERE run_id = %s AND limit_id = %s"
                params: list[Any] = [s.run_id, limit_id]
                if target is not None:
                    q += " AND as_of <= %s"
                    params.append(target)
                row = conn.execute(q + " ORDER BY as_of DESC LIMIT 1", params).fetchone()
            if row is None:
                return None
            acts = conn.execute(ACTION_SELECT + " WHERE breach_id = %s ORDER BY id",
                                (int(row[0]),)).fetchall()
            lid = row[3]
            hist_q = BREACH_SELECT + " WHERE run_id = %s AND limit_id = %s AND as_of <= %s"
            hist = conn.execute(hist_q + " ORDER BY as_of DESC LIMIT %s",
                                (s.run_id, lid, row[2], BREACH_HISTORY + 1)).fetchall()
        except psycopg.errors.UndefinedTable:
            return None
    action_recs = [ActionRecord.from_row(a) for a in acts]
    rec = BreachRecord.from_row(row, action_recs, False)
    breach = rec.to_dict()
    breach["actions"] = [_mask_action(a.to_dict(), a, target) for a in action_recs]
    spec = s.limits_config.get(lid) if s.limits_config is not None else None
    threshold_gap = None
    if rec.value is not None and rec.threshold is not None:
        threshold_gap = {
            "value_minus_threshold": str(rec.value - rec.threshold),
            "value_to_threshold": _ratio(rec.value, rec.threshold),
        }
    history = [
        {k: h[k] for k in ("breach_id", "as_of", "value", "previous_state", "new_state")}
        for h in (BreachRecord.from_row(r, (), False).to_dict() for r in hist)
        if h["breach_id"] != rec.id
    ][:BREACH_HISTORY]
    effective = target or rec.as_of
    return {
        "tool": "get_limit_breach",
        "run_id": s.run_id,
        "as_of": effective,
        "stale": rec.stale,
        "stale_inputs": list(rec.stale_inputs),
        "breach": breach,
        "threshold_gap": threshold_gap,
        "limit": None if spec is None else {
            "id": spec.id,
            "description": spec.description,
            "direction": spec.direction,
            "thresholds": {"yellow": None if spec.yellow is None else str(spec.yellow),
                           "red": None if spec.red is None else str(spec.red)},
            "owner": spec.owner,
            "metric": spec.metric.to_dict(),
        },
        "previous_transitions": history,
        "note": ("Aksiyonlar yalnızca öneridir; onay/ret insan tarafından verilir "
                 "(ADR-0004). Agent aksiyon alamaz."),
    }


# --------------------------------------------------------------------------------------
# get_price_history
# --------------------------------------------------------------------------------------


def _bucket(points: list[tuple[datetime, Decimal, bool]], interval_s: int | None
            ) -> list[tuple[datetime, Decimal, bool]]:
    if interval_s is None:
        return points
    out: dict[int, tuple[datetime, Decimal, bool]] = {}
    for t, p, st in points:  # ascending; last in bucket wins (close)
        out[int(t.timestamp()) // interval_s] = (t, p, st)
    return [out[k] for k in sorted(out)]


def price_history_view(
    s: ApiState, *, asset: str, start: datetime, end: datetime, interval: str
) -> dict[str, Any]:
    asset = asset.strip().upper()
    raw: list[tuple[datetime, Decimal, bool]] = []
    source = "metric_snapshots.valuation"
    quote = "TRY"
    with s.pg() as conn:
        try:
            rows = conn.execute(
                "SELECT as_of, payload->'by_asset'->%s FROM metric_snapshots "
                "WHERE run_id = %s AND kind = 'valuation' AND as_of >= %s AND as_of <= %s "
                "ORDER BY as_of",
                (asset, s.run_id, start, end),
            ).fetchall()
        except psycopg.errors.UndefinedTable:
            rows = []
        for t, a in rows:
            if not a:
                continue
            p = _dec(a.get("price_try"))
            if p is not None:
                raw.append((t, p, bool(a.get("stale"))))
        if not raw:
            source = "price_ticks"
            try:
                ticks = conn.execute(
                    "SELECT event_time, price, quote_asset FROM price_ticks "
                    "WHERE asset = %s AND event_time >= %s AND event_time <= %s "
                    "ORDER BY (quote_asset = 'TRY') DESC, quote_asset, event_time, id",
                    (asset, start, end),
                ).fetchall()
            except psycopg.errors.UndefinedTable:
                ticks = []
            if ticks:
                quote = ticks[0][2]
                raw = [(t, Decimal(p), False) for t, p, q in ticks if q == quote]
    pts = _bucket(raw, INTERVALS[interval])
    truncated = len(pts) > MAX_PRICE_POINTS
    if truncated:
        pts = pts[-MAX_PRICE_POINTS:]
    summary: dict[str, Any] | None = None
    stale = True
    if pts:
        prices = [p for _, p, _ in pts]
        first, last = prices[0], prices[-1]
        hi, lo = max(prices), min(prices)
        last_t = pts[-1][0]
        stale = pts[-1][2] or (end - last_t) > PRICE_STALE_AFTER
        summary = {
            "first": str(first), "first_t": pts[0][0], "last": str(last), "last_t": last_t,
            "min": str(lo), "max": str(hi),
            "change": str(last - first),
            "change_pct": _pct_change(last, first),
            "drawdown_from_max_pct": _pct_change(last, hi),
            "points": len(pts),
            "last_age_seconds": _seconds(end - last_t),
        }
    return {
        "tool": "get_price_history",
        "run_id": s.run_id,
        "as_of": end,
        "asset": asset,
        "quote_asset": quote,
        "start": start,
        "end": end,
        "interval": interval,
        "source": source if pts else None,
        "stale": stale,
        "stale_inputs": [f"{asset}/{quote}"] if stale else [],
        "truncated": truncated,
        "summary": summary,
        "points": [{"t": t, "price": str(p), "stale": st} for t, p, st in pts],
    }


# --------------------------------------------------------------------------------------
# get_news
# --------------------------------------------------------------------------------------


def _load_news(as_of: datetime, window: timedelta) -> tuple[list[dict[str, Any]], bool]:
    """Delegate to ``agent.news.load_news(as_of, window)``; ([], False) if unavailable."""
    try:
        from agent.news import load_news  # type: ignore[attr-defined]
    except ImportError:
        return [], False
    return list(load_news(as_of, window)), True


def _published(item: Mapping[str, Any]) -> datetime | None:
    v = item.get("published_at")
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc) if v.tzinfo else None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else None


NEWS_FIELDS = ("id", "published_at", "title", "summary", "source", "tags", "assets",
               "counterparties")


def news_view(s: ApiState, *, as_of: datetime, window_hours: int,
              loader: Any = None) -> dict[str, Any]:
    window = timedelta(hours=window_hours)
    if loader is None:
        items, available = _load_news(as_of, window)
    else:
        items, available = list(loader(as_of, window)), True
    lo = as_of - window
    kept: list[dict[str, Any]] = []
    for it in items:
        t = _published(it)
        if t is None or t > as_of or t < lo:  # defensive: never leak future news
            continue
        kept.append({**{k: it.get(k) for k in NEWS_FIELDS}, "published_at": t})
    kept.sort(key=lambda x: (x["published_at"], str(x.get("id"))), reverse=True)
    return {
        "tool": "get_news",
        "run_id": s.run_id,
        "as_of": as_of,
        "window_hours": window_hours,
        "source_available": available,
        "stale": not available,
        "stale_inputs": [] if available else ["news"],
        "count": len(kept),
        "items": kept,
    }
