"""Limit definitions, limit-engine and action state machine (Hafta 5; FR-6, ADR-0004).

Isolation: PostgreSQL `demoborsa_risk_test_limits`, Redis `redis://localhost:6379/11`
with run_id-scoped keys (one run_id per test).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
import redis

from events.envelope import EventEnvelope
from events.migrations import bootstrap_week2_accounts, ensure_test_database
from events.streams import (
    CG_LIMITS,
    STREAM_APPROVALS,
    STREAM_BREACHES,
    STREAM_METRICS,
    StreamClient,
)
from limits.config import (
    LimitConfigError,
    Observation,
    classify,
    load_limits_config,
    observe,
    parse_limits_config,
)
from limits.engine import LimitEngine
from limits.store import LimitStore, apply_week5_migrations

ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
LIMITS_DB_NAME = "demoborsa_risk_test_limits"
LIMITS_REDIS_URL = "redis://localhost:6379/11"
REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_PATH = REPO_ROOT / "seed.yaml"
LOCATIONS_PATH = REPO_ROOT / "config" / "locations.yaml"
PRICING_PATH = REPO_ROOT / "config" / "pricing.yaml"
SEED_TIME = datetime(2022, 11, 6, 0, 0, tzinfo=timezone.utc)
T0 = SEED_TIME + timedelta(hours=1)
CFG = load_limits_config()


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def limits_dsn() -> str:
    dsn = ensure_test_database(ADMIN_DSN, LIMITS_DB_NAME)
    apply_week5_migrations(dsn)
    return dsn


@pytest.fixture()
def clean_db(limits_dsn: str) -> str:
    with psycopg.connect(limits_dsn) as conn:
        conn.execute("TRUNCATE TABLE action_requests, limit_breaches RESTART IDENTITY CASCADE")
    return limits_dsn


@pytest.fixture()
def r11() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(LIMITS_REDIS_URL)
    client.flushdb()
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


def metrics_payload(
    as_of: datetime,
    *,
    lcr: str | None = "2.0",
    cp_max: str = "192500000",
    equity: str = "77750000",
    hhi: str = "0.187",
    share: str = "0.0908",
    gross: str = "57750000",
    stale: dict[str, list[str]] | None = None,
    extra: dict[str, dict[str, Any]] | None = None,
    drop: tuple[str, ...] = (),
) -> dict[str, Any]:
    stale = stale or {}
    metrics: dict[str, dict[str, Any]] = {
        "valuation": {"house_equity_try": equity, "total_assets_try": "2120750000"},
        "lcr": {"lcr": lcr, "band": "green"},
        "counterparty": {
            "max_exposure_try": cp_max,
            "house_equity_try": equity,
            "max_share_of_total_assets": share,
            "max_exposure_counterparty": "assets:offshore_ftx",
            "hhi": hhi,
        },
        "net_open_position": {"gross_exposure_try": gross},
    }
    for k, v in (extra or {}).items():
        metrics[k] = dict(v)
    for k in drop:
        metrics.pop(k, None)
    union: set[str] = set()
    for k, payload in metrics.items():
        s = sorted(stale.get(k, []))
        payload["stale_inputs"] = s
        payload["stale"] = bool(s)
        union |= set(s)
    return {
        "as_of": as_of.isoformat(),
        "run_id": "x",
        "ledger_watermark": as_of.isoformat(),
        "max_entry_id": 7,
        "price_snapshot_id": 42,
        "stale": bool(union),
        "stale_inputs": sorted(union),
        "metrics": metrics,
    }


def publish_metrics(sc: StreamClient, as_of: datetime, **kw: Any) -> None:
    sc.publish(
        STREAM_METRICS,
        EventEnvelope(
            event_id=f"metrics:{sc.run_id}:{as_of.isoformat()}",
            event_type="metrics",
            event_time=as_of,
            source="risk-engine",
            seq=int(as_of.timestamp() * 1000),
            run_id=sc.run_id,
            payload=metrics_payload(as_of, **kw),
        ),
    )


def make_engine(dsn: str, r: redis.Redis, run_id: str) -> tuple[LimitEngine, StreamClient]:
    sc = StreamClient(redis_client=r, run_id=run_id)
    eng = LimitEngine(stream_client=sc, dsn=dsn, consumer_name=f"le-{run_id}")
    eng.initialize()
    return eng, sc


def breach_rows(dsn: str, run_id: str, limit_id: str | None = None) -> list[dict[str, Any]]:
    q = (
        "SELECT as_of, limit_id, previous_state, new_state, value, threshold, stale, "
        "price_snapshot_id, ledger_watermark, max_entry_id, metrics_event_id "
        "FROM limit_breaches WHERE run_id = %s"
    )
    params: list[Any] = [run_id]
    if limit_id:
        q += " AND limit_id = %s"
        params.append(limit_id)
    cols = ["as_of", "limit_id", "previous_state", "new_state", "value", "threshold", "stale",
            "price_snapshot_id", "ledger_watermark", "max_entry_id", "metrics_event_id"]
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(q + " ORDER BY as_of, limit_id", params).fetchall()
    return [dict(zip(cols, r)) for r in rows]


def action_rows(dsn: str, run_id: str, limit_id: str | None = None) -> list[dict[str, Any]]:
    q = ("SELECT id, limit_id, action_type, severity, requires_approval, status, target, "
         "message, decision FROM action_requests WHERE run_id = %s")
    params: list[Any] = [run_id]
    if limit_id:
        q += " AND limit_id = %s"
        params.append(limit_id)
    cols = ["id", "limit_id", "action_type", "severity", "requires_approval", "status",
            "target", "message", "decision"]
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(q + " ORDER BY id", params).fetchall()
    return [dict(zip(cols, r)) for r in rows]


def breach_messages(r: redis.Redis, sc: StreamClient) -> list[EventEnvelope]:
    return [EventEnvelope.from_redis_fields(f) for _i, f in r.xrange(sc.stream_key(STREAM_BREACHES))]


def decide_in_pg(dsn: str, action_id: int, decision: str, who: str = "cro") -> None:
    """What the api does (decision fields only); used where the api is not under test."""
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "UPDATE action_requests SET decision=%s, decided_by=%s, decided_at=now(), "
            "reason='test' WHERE id=%s AND decision IS NULL",
            (decision, who, action_id),
        )


def publish_approval(sc: StreamClient, action_id: int, decision: str) -> None:
    sc.publish(
        STREAM_APPROVALS,
        EventEnvelope(
            event_id=f"approval:{sc.run_id}:{action_id}",
            event_type="action_decision",
            event_time=T0,
            source="api",
            run_id=sc.run_id,
            payload={"action_request_id": action_id, "decision": decision},
        ),
    )


# ---------------------------------------------------------------------------
# Config & pure evaluation
# ---------------------------------------------------------------------------


def test_limits_yaml_loads_with_required_limits() -> None:
    ids = {lim.id for lim in CFG.limits}
    assert {
        "liquidity.lcr",
        "counterparty.max_exposure_to_equity",
        "counterparty.largest_share",
        "counterparty.hhi",
        "market_risk.es_to_equity",
        "market_risk.nop_gross_to_equity",
        "stress.worst_loss_to_equity",
        "data_quality.price_feed_stale",
    } <= ids
    for lim in CFG.limits:
        assert lim.owner
        for a in lim.actions_for("YELLOW"):
            assert not a.requires_approval  # approval actions only under red
    stress = CFG.get("stress.worst_loss_to_equity")
    assert stress is not None and stress.metric.kind == "stress"
    assert stress.metric.path == "worst_loss_to_equity"
    dq = CFG.get("data_quality.price_feed_stale")
    assert dq is not None and dq.direction == "flag" and dq.flag_state == "YELLOW"
    lcr = CFG.get("liquidity.lcr")
    assert lcr is not None and lcr.yellow == Decimal("1.5") and lcr.red == Decimal("1.0")


@pytest.mark.parametrize(
    "mutate, match",
    [
        (lambda d: d["limits"][0].update(thresholds={"yellow": "2", "red": "1"}), "yellow < red"),
        (lambda d: d["limits"][0].update(thresholds={"yellow": 0.5, "red": "1"}), "decimal string"),
        (lambda d: d["limits"].append(dict(d["limits"][0])), "duplicate limit ids"),
        (lambda d: d["limits"][0]["actions"]["yellow"].append(
            {"key": "h", "type": "hedge_suggestion", "template": "x"}), "only allowed under red"),
        (lambda d: d["limits"][0]["actions"]["red"].append(
            {"key": "x", "type": "transfer_money", "template": "x"}), "unknown action type"),
        (lambda d: d["limits"][0]["actions"]["red"].append(
            {"key": "a2", "type": "alert", "requires_approval": True, "template": "x"}),
         "fixed by type"),
        (lambda d: d["limits"][0].pop("owner"), "owner"),
    ],
)
def test_config_validation(mutate: Any, match: str) -> None:
    data: dict[str, Any] = {
        "limits": [{
            "id": "x", "metric": {"kind": "k", "path": "p"}, "direction": "above",
            "thresholds": {"yellow": "1", "red": "2"}, "owner": "o",
            "actions": {"yellow": [{"key": "alert", "type": "alert", "template": "t"}],
                        "red": [{"key": "alert", "type": "alert", "template": "t"}]},
        }]
    }
    parse_limits_config(data)  # baseline valid
    mutate(data)
    with pytest.raises(LimitConfigError, match=match):
        parse_limits_config(data)


def test_observe_missing_ratio_and_infinite() -> None:
    es = CFG.get("market_risk.es_to_equity")
    stress = CFG.get("stress.worst_loss_to_equity")
    cp = CFG.get("counterparty.max_exposure_to_equity")
    assert es and stress and cp
    msg = metrics_payload(T0)
    # hourly kinds absent -> missing (no evaluation, never "green")
    assert observe(es, msg) is None
    assert observe(stress, msg) is None
    # VaR insufficient_data -> es_try null -> missing
    msg_var = metrics_payload(T0, extra={"market_risk": {"var": {"historical": {"es_try": None}}}})
    assert observe(es, msg_var) is None
    msg_var = metrics_payload(
        T0, extra={"market_risk": {"var": {"historical": {"es_try": "15550000"}}}}
    )
    obs = observe(es, msg_var)
    assert obs is not None and obs.value == Decimal("0.2")
    obs = observe(cp, msg)
    assert obs is not None
    assert obs.value.quantize(Decimal("0.01")) == Decimal("2.48")
    # negative equity -> ratio is the worst possible value
    obs = observe(cp, metrics_payload(T0, equity="-1000"))
    assert obs is not None and obs.infinite and obs.value is None
    assert classify(cp, obs, "GREEN").colour == "RED"
    # stale propagation per family; the message-level flag feeds the data-quality limit
    obs = observe(cp, metrics_payload(T0, stale={"counterparty": ["FTT"]}))
    assert obs is not None and obs.stale_inputs == frozenset({"FTT"})
    dq = CFG.get("data_quality.price_feed_stale")
    assert dq is not None
    obs = observe(dq, metrics_payload(T0, stale={"valuation": ["BTC"]}))
    assert obs is not None and obs.flag is True and not obs.stale


def test_classify_hysteresis_and_stale_rule() -> None:
    lcr = CFG.get("liquidity.lcr")  # below: yellow 1.5, red 1.0, hysteresis 5 %
    assert lcr is not None

    def o(v: str, stale: bool = False) -> Observation:
        return Observation(value=Decimal(v), stale_inputs=frozenset({"BTC"} if stale else ()))

    assert classify(lcr, o("1.6"), "GREEN").colour == "GREEN"
    assert classify(lcr, o("1.5"), "GREEN").colour == "YELLOW"  # boundary inclusive
    assert classify(lcr, o("0.9"), "GREEN").colour == "RED"     # may skip yellow
    # improving needs to clear the threshold by 5 %: red->yellow above 1.05, yellow->green above 1.575
    assert classify(lcr, o("1.04"), "RED").colour == "RED"
    assert classify(lcr, o("1.06"), "RED").colour == "YELLOW"
    assert classify(lcr, o("1.56"), "YELLOW").colour == "YELLOW"
    assert classify(lcr, o("1.58"), "YELLOW").colour == "GREEN"
    assert classify(lcr, o("1.56"), "RED").colour == "YELLOW"
    assert classify(lcr, o("3"), "RED").colour == "GREEN"
    # stale data may worsen but never improve
    c = classify(lcr, o("3", stale=True), "RED")
    assert c.colour == "RED" and c.held_by_stale and c.raw == "GREEN"
    assert classify(lcr, o("0.5", stale=True), "GREEN").colour == "RED"
    assert classify(lcr, o("1.2", stale=True), "GREEN").colour == "YELLOW"


# ---------------------------------------------------------------------------
# limit-engine (PG + Redis)
# ---------------------------------------------------------------------------


def test_seed_like_metrics_are_all_green_no_breach(clean_db: str, r11: redis.Redis) -> None:
    eng, sc = make_engine(clean_db, r11, "lim-green")
    publish_metrics(sc, at(0))
    res = eng.process_once()
    assert len(res.metrics) == 1 and res.breaches == []
    assert breach_rows(clean_db, "lim-green") == []
    status = eng.current_status()
    assert status["counterparty.max_exposure_to_equity"]["colour"] == "GREEN"
    assert Decimal(status["counterparty.max_exposure_to_equity"]["last_value"]).quantize(
        Decimal("0.01")) == Decimal("2.48")
    # stress / ES not computed yet -> never evaluated
    assert status["stress.worst_loss_to_equity"]["last_value"] is None
    assert "stress.worst_loss_to_equity" in res.metrics[0].missing


def test_colour_transitions_write_breaches_actions_and_stream(
    clean_db: str, r11: redis.Redis
) -> None:
    run = "lim-trans"
    eng, sc = make_engine(clean_db, r11, run)
    publish_metrics(sc, at(0), lcr="2.0")
    publish_metrics(sc, at(1), lcr="1.4")   # -> YELLOW
    publish_metrics(sc, at(2), lcr="0.95")  # -> RED
    eng.process_once()

    rows = breach_rows(clean_db, run, "liquidity.lcr")
    assert [(r["previous_state"], r["new_state"]) for r in rows] == [
        ("GREEN", "YELLOW"), ("YELLOW", "RED")
    ]
    assert rows[0]["value"] == Decimal("1.4") and rows[0]["threshold"] == Decimal("1.5")
    assert rows[1]["value"] == Decimal("0.95") and rows[1]["threshold"] == Decimal("1.0")
    # NFR-8 audit references
    assert rows[1]["price_snapshot_id"] == 42 and rows[1]["max_entry_id"] == 7
    assert rows[1]["ledger_watermark"] == at(2)
    assert rows[1]["metrics_event_id"] == f"metrics:{run}:{at(2).isoformat()}"

    acts = action_rows(clean_db, run, "liquidity.lcr")
    assert [(a["severity"], a["action_type"], a["status"]) for a in acts] == [
        ("YELLOW", "alert", "NOTIFIED"),
        ("RED", "alert", "NOTIFIED"),
        ("RED", "withdrawal_slowdown", "PENDING_APPROVAL"),
    ]
    assert "0.9500" in acts[2]["message"]

    msgs = [m for m in breach_messages(r11, sc) if m.event_type == "limit_breach"]
    assert [m.event_id for m in msgs] == [
        f"breach:{run}:liquidity.lcr:{at(1).isoformat()}",
        f"breach:{run}:liquidity.lcr:{at(2).isoformat()}",
    ]
    red = msgs[1].payload
    assert red["new_state"] == "RED" and red["previous_state"] == "YELLOW"
    assert red["transition"] == "worsened" and red["value"] == "0.95"
    assert [a["status"] for a in red["actions"]] == ["NOTIFIED", "PENDING_APPROVAL"]
    assert red["details"]["owner"] == "Hazine Müdürü"
    assert eng.current_status()["liquidity.lcr"]["status"] == "RED_PENDING_APPROVAL"
    # consumer group fully acked
    pending = r11.xpending(sc.stream_key(STREAM_METRICS), CG_LIMITS)
    assert pending["pending"] == 0


def test_green_to_red_directly_gives_one_alert_and_target(clean_db: str, r11: redis.Redis) -> None:
    run = "lim-g2r"
    eng, sc = make_engine(clean_db, r11, run)
    publish_metrics(sc, at(0), cp_max="400000000")  # 400 / 77.75 = 5.14x -> RED
    eng.process_once()
    rows = breach_rows(clean_db, run, "counterparty.max_exposure_to_equity")
    assert [(r["previous_state"], r["new_state"]) for r in rows] == [("GREEN", "RED")]
    acts = action_rows(clean_db, run, "counterparty.max_exposure_to_equity")
    assert [(a["action_type"], a["status"], a["target"]) for a in acts] == [
        ("alert", "NOTIFIED", "assets:offshore_ftx"),
        ("stop_new_transfers", "PENDING_APPROVAL", "assets:offshore_ftx"),
    ]
    assert acts[1]["message"].startswith("assets:offshore_ftx hesabına yeni transferleri durdur")


def test_stale_metric_cannot_improve_but_can_worsen(clean_db: str, r11: redis.Redis) -> None:
    run = "lim-stale"
    eng, sc = make_engine(clean_db, r11, run)
    publish_metrics(sc, at(0), lcr="0.9")                                   # RED
    publish_metrics(sc, at(1), lcr="3.0", stale={"lcr": ["USDT/TRY"]})      # stale: hold RED
    eng.process_once()
    rows = breach_rows(clean_db, run, "liquidity.lcr")
    assert [(r["previous_state"], r["new_state"]) for r in rows] == [("GREEN", "RED")]
    assert eng.states["liquidity.lcr"].colour == "RED"
    # the stale feed itself raises the YELLOW data-quality limit
    dq = breach_rows(clean_db, run, "data_quality.price_feed_stale")
    assert [(r["new_state"], r["as_of"]) for r in dq] == [("YELLOW", at(1))]

    publish_metrics(sc, at(2), lcr="3.0")  # fresh -> GREEN, pending approval expires
    eng.process_once()
    rows = breach_rows(clean_db, run, "liquidity.lcr")
    assert [(r["previous_state"], r["new_state"]) for r in rows][-1] == ("RED", "GREEN")
    acts = action_rows(clean_db, run, "liquidity.lcr")
    assert [a["status"] for a in acts if a["requires_approval"]] == ["EXPIRED"]
    assert breach_rows(clean_db, run, "data_quality.price_feed_stale")[-1]["new_state"] == "GREEN"
    expired_msgs = [m for m in breach_messages(r11, sc) if m.event_type == "action_status_changed"]
    assert [m.payload["new_status"] for m in expired_msgs] == ["EXPIRED"]

    # stale data may worsen
    eng2, sc2 = make_engine(clean_db, r11, run + "-w")
    publish_metrics(sc2, at(0), lcr="1.2", stale={"lcr": ["BTC"]})
    eng2.process_once()
    w = breach_rows(clean_db, run + "-w", "liquidity.lcr")
    assert [(r["new_state"], r["stale"]) for r in w] == [("YELLOW", True)]


def test_missing_metric_no_transition_then_stress_kind_appears(
    clean_db: str, r11: redis.Redis
) -> None:
    run = "lim-missing"
    eng, sc = make_engine(clean_db, r11, run)
    publish_metrics(sc, at(0), lcr="0.9")
    publish_metrics(sc, at(1), lcr=None)            # lcr null -> missing, stays RED
    publish_metrics(sc, at(2), drop=("lcr",))       # kind absent -> stays RED
    eng.process_once()
    assert len(breach_rows(clean_db, run, "liquidity.lcr")) == 1
    assert eng.states["liquidity.lcr"].colour == "RED"

    # Week 6 stress provider output (kind "stress", hourly) just works
    publish_metrics(sc, at(60), extra={"stress": {"worst_loss_to_equity": "1.2"}})
    eng.process_once()
    rows = breach_rows(clean_db, run, "stress.worst_loss_to_equity")
    assert [(r["new_state"], r["value"]) for r in rows] == [("RED", Decimal("1.2"))]
    acts = action_rows(clean_db, run, "stress.worst_loss_to_equity")
    assert sorted((a["action_type"], a["status"]) for a in acts) == [
        ("alert", "NOTIFIED"),
        ("hedge_suggestion", "PENDING_APPROVAL"),
        ("stop_new_transfers", "PENDING_APPROVAL"),
    ]
    publish_metrics(sc, at(61))  # next non-hourly epoch has no stress kind -> unchanged
    eng.process_once()
    assert eng.states["stress.worst_loss_to_equity"].colour == "RED"


def test_resent_and_late_metrics_are_deduplicated(clean_db: str, r11: redis.Redis) -> None:
    run = "lim-dedupe"
    eng, sc = make_engine(clean_db, r11, run)
    publish_metrics(sc, at(0), lcr="1.4")
    publish_metrics(sc, at(0), lcr="1.4")   # risk-engine re-send (same event_id/as_of)
    res = eng.process_once()
    assert [m.skipped for m in res.metrics] == [None, "duplicate"]
    publish_metrics(sc, at(0), lcr="0.5")   # re-send with any content is still a duplicate
    publish_metrics(sc, at(-5), lcr="0.5")  # older than the last evaluated epoch: late
    res = eng.process_once()
    assert [m.skipped for m in res.metrics] == ["late", "duplicate"]  # sorted by as_of
    assert len(breach_rows(clean_db, run)) == 1
    assert len([m for m in breach_messages(r11, sc) if m.event_type == "limit_breach"]) == 1
    # strict as_of order inside one read even if the stream order is shuffled
    publish_metrics(sc, at(3), lcr="2.0")
    publish_metrics(sc, at(2), lcr="0.9")
    eng.process_once()
    rows = breach_rows(clean_db, run, "liquidity.lcr")
    assert [(r["as_of"], r["new_state"]) for r in rows] == [
        (at(0), "YELLOW"), (at(2), "RED"), (at(3), "GREEN")
    ]


def test_no_flapping_with_hysteresis(clean_db: str, r11: redis.Redis) -> None:
    run = "lim-flap"
    eng, sc = make_engine(clean_db, r11, run)
    series = ["1.49", "1.51", "1.52", "1.49", "1.55", "1.50", "1.57", "1.49", "1.56"]
    for i, v in enumerate(series):
        publish_metrics(sc, at(i), lcr=v)
    eng.process_once()
    rows = breach_rows(clean_db, run, "liquidity.lcr")
    assert [(r["previous_state"], r["new_state"]) for r in rows] == [("GREEN", "YELLOW")]
    publish_metrics(sc, at(20), lcr="1.60")  # clears 1.5 x 1.05 = 1.575
    eng.process_once()
    rows = breach_rows(clean_db, run, "liquidity.lcr")
    assert [(r["previous_state"], r["new_state"]) for r in rows] == [
        ("GREEN", "YELLOW"), ("YELLOW", "GREEN")
    ]
    assert rows[1]["threshold"] == Decimal("1.5")


def test_restart_recovers_state_from_pg(clean_db: str, r11: redis.Redis) -> None:
    run = "lim-restart"
    eng, sc = make_engine(clean_db, r11, run)
    publish_metrics(sc, at(0), lcr="0.9", cp_max="250000000")
    eng.process_once()
    assert eng.states["liquidity.lcr"].colour == "RED"
    assert eng.states["counterparty.max_exposure_to_equity"].colour == "YELLOW"

    # new process: colours rebuilt from limit_breaches, last batch re-published (same ids)
    eng2, _ = make_engine(clean_db, r11, run)
    assert eng2.states["liquidity.lcr"].colour == "RED"
    assert eng2.states["counterparty.max_exposure_to_equity"].colour == "YELLOW"
    assert eng2.last_as_of == at(0)
    ids = [m.event_id for m in breach_messages(r11, sc) if m.event_type == "limit_breach"]
    assert len(ids) == 4 and len(set(ids)) == 2
    assert eng2.current_status()["liquidity.lcr"]["status"] == "RED_PENDING_APPROVAL"

    publish_metrics(sc, at(0), lcr="0.9", cp_max="250000000")  # re-send after restart
    publish_metrics(sc, at(1), lcr="0.8", cp_max="250000000")  # still RED/YELLOW
    res = eng2.process_once()
    assert [m.skipped for m in res.metrics] == ["duplicate", None]
    assert res.breaches == []
    assert len(breach_rows(clean_db, run)) == 2
    assert len(action_rows(clean_db, run, "liquidity.lcr")) == 2


def test_crash_between_commit_and_xadd_is_recovered(
    clean_db: str, r11: redis.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = "lim-crash"
    eng, sc = make_engine(clean_db, r11, run)
    publish_metrics(sc, at(0), lcr="1.4")
    orig = sc.publish

    def boom(stream: str, env: EventEnvelope) -> str:
        if stream == STREAM_BREACHES:
            raise redis.ConnectionError("simulated crash after COMMIT")
        return orig(stream, env)

    monkeypatch.setattr(sc, "publish", boom)
    with pytest.raises(redis.ConnectionError):
        eng.process_once()
    monkeypatch.setattr(sc, "publish", orig)
    assert len(breach_rows(clean_db, run)) == 1          # PG first
    assert breach_messages(r11, sc) == []                # XADD lost
    assert r11.xpending(sc.stream_key(STREAM_METRICS), CG_LIMITS)["pending"] == 1

    eng2 = LimitEngine(stream_client=sc, dsn=clean_db, consumer_name=f"le-{run}")
    eng2.initialize()                                    # re-publishes last batch
    res = eng2.recover_pending()                         # pending message: duplicate
    assert [m.skipped for m in res.metrics] == ["duplicate"]
    msgs = breach_messages(r11, sc)
    assert [m.payload["new_state"] for m in msgs] == ["YELLOW"]
    assert r11.xpending(sc.stream_key(STREAM_METRICS), CG_LIMITS)["pending"] == 0
    assert len(breach_rows(clean_db, run)) == 1


def test_approval_flow_mitigated_and_rejected(clean_db: str, r11: redis.Redis) -> None:
    run = "lim-approve"
    eng, sc = make_engine(clean_db, r11, run)
    publish_metrics(sc, at(0), extra={"stress": {"worst_loss_to_equity": "1.5"}})
    eng.process_once()
    st = eng.current_status()["stress.worst_loss_to_equity"]
    assert st["status"] == "RED_PENDING_APPROVAL"
    acts = {a["action_type"]: a for a in action_rows(clean_db, run) if a["requires_approval"]}

    # an approval message without a PG decision is ignored (PG is the truth)
    publish_approval(sc, acts["hedge_suggestion"]["id"], "approve")
    res = eng.process_once()
    assert res.approvals[0].changed is False
    assert res.approvals[0].record is not None
    assert res.approvals[0].record.status == "PENDING_APPROVAL"

    decide_in_pg(clean_db, acts["stop_new_transfers"]["id"], "approve")
    decide_in_pg(clean_db, acts["hedge_suggestion"]["id"], "reject")
    publish_approval(sc, acts["stop_new_transfers"]["id"], "approve")
    publish_approval(sc, acts["hedge_suggestion"]["id"], "reject")
    res = eng.process_once()
    assert [a.record.status for a in res.approvals if a.record] == ["MITIGATED", "REJECTED"]
    statuses = {a["action_type"]: a["status"] for a in action_rows(clean_db, run)}
    assert statuses == {
        "alert": "NOTIFIED", "stop_new_transfers": "MITIGATED", "hedge_suggestion": "REJECTED"
    }
    assert eng.current_status()["stress.worst_loss_to_equity"]["status"] == "MITIGATED"
    changes = [m.payload for m in breach_messages(r11, sc) if m.event_type == "action_status_changed"]
    assert [(c["previous_status"], c["new_status"]) for c in changes] == [
        ("PENDING_APPROVAL", "MITIGATED"), ("PENDING_APPROVAL", "REJECTED")
    ]
    # redelivered approval: idempotent (no change, same event id re-published)
    publish_approval(sc, acts["stop_new_transfers"]["id"], "approve")
    res = eng.process_once()
    assert res.approvals[0].changed is False

    # decided while limit-engine was down and the approvals XADD was lost: reconciled on start
    publish_metrics(sc, at(1), extra={"stress": {"worst_loss_to_equity": "0.1"}})
    publish_metrics(sc, at(2), extra={"stress": {"worst_loss_to_equity": "2.0"}})
    eng.process_once()
    new = [a for a in action_rows(clean_db, run, "stress.worst_loss_to_equity")
           if a["status"] == "PENDING_APPROVAL"]
    assert len(new) == 2
    decide_in_pg(clean_db, new[0]["id"], "approve")
    eng2, _ = make_engine(clean_db, r11, run)
    assert {a["id"]: a["status"] for a in action_rows(clean_db, run)}[new[0]["id"]] == "MITIGATED"
    assert eng2.current_status()["stress.worst_loss_to_equity"]["status"] == "RED_PENDING_APPROVAL"


def test_db_constraints_protect_state_machine(clean_db: str, r11: redis.Redis) -> None:
    run = "lim-constraints"
    eng, sc = make_engine(clean_db, r11, run)
    publish_metrics(sc, at(0), lcr="0.5")
    eng.process_once()
    acts = action_rows(clean_db, run, "liquidity.lcr")
    alert = next(a for a in acts if a["action_type"] == "alert")
    pending = next(a for a in acts if a["requires_approval"])
    with psycopg.connect(clean_db) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):  # alerts cannot be decided
            conn.execute(
                "UPDATE action_requests SET decision='approve', decided_by='x', "
                "decided_at=now(), reason='r' WHERE id=%s", (alert["id"],)
            )
    with psycopg.connect(clean_db) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):  # MITIGATED requires approve
            conn.execute("UPDATE action_requests SET status='MITIGATED' WHERE id=%s",
                         (pending["id"],))
    with psycopg.connect(clean_db) as conn:
        with pytest.raises(psycopg.errors.CheckViolation):  # reason is mandatory
            conn.execute(
                "UPDATE action_requests SET decision='approve', decided_by='x', "
                "decided_at=now(), reason='  ' WHERE id=%s", (pending["id"],)
            )


def _real_risk_epoch(
    dsn: str, r: redis.Redis, run: str, e: datetime, *, frozen: tuple[str, ...] = ()
) -> tuple[StreamClient, list[Any]]:
    """Seed ledger + one epoch of seed prices through the real risk-engine."""
    from risk.engine import RiskEngine
    from risk.market_models import MarketRiskConfig
    from risk.store import apply_week4_migrations

    apply_week4_migrations(dsn)
    bootstrap_week2_accounts(dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "TRUNCATE TABLE metric_snapshots, price_snapshots, price_ticks, ledger_watermarks, "
            "internal_transfers, postings, journal_entries, accounts RESTART IDENTITY CASCADE"
        )
    bootstrap_week2_accounts(dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)

    sc = StreamClient(redis_client=r, run_id=run)
    risk = RiskEngine(stream_client=sc, dsn=dsn, pricing_config_path=PRICING_PATH,
                      market_config=MarketRiskConfig(min_observations=30, lookback_days=60),
                      consumer_name=f"risk-{run}", frozen_counterparties=frozen)
    risk.initialize()
    prices = {"BTC": "100000", "ETH": "3000", "USDC": "1", "SOL": "200", "FTT": "20"}
    for i, (asset, px) in enumerate(sorted(prices.items())):
        sc.publish("prices", EventEnvelope(
            event_id=f"px-{asset}", event_type="price_tick", event_time=e, source="sim",
            seq=i + 1, run_id=run, payload={"asset": asset, "quote_asset": "USDT", "price": px}))
    sc.publish("prices", EventEnvelope(
        event_id="px-usdttry", event_type="price_tick", event_time=e, source="sim", seq=8,
        run_id=run, payload={"asset": "USDT", "quote_asset": "TRY", "price": "35"}))
    sc.publish("prices", EventEnvelope(
        event_id="epoch", event_type="epoch_end", event_time=e, source="sim", seq=9,
        run_id=run, payload={"barrier_time": e.isoformat()}))
    sc.publish("ledger_committed", EventEnvelope(
        event_id="lc-1", event_type="ledger_committed", event_time=e, source="ledger-writer",
        seq=1, run_id=run, payload={"batch_seq": 1, "prev_watermark": SEED_TIME.isoformat(),
                                    "watermark": e.isoformat(), "max_entry_id": 1,
                                    "deltas": []}))
    try:
        out = risk.process_once()
    finally:
        risk.close()
    return sc, out


def test_real_risk_engine_metrics_feed_limit_engine(clean_db: str, r11: redis.Redis) -> None:
    """Seed balance sheet through the real risk-engine: every evaluated limit is GREEN and
    the counterparty limit sees FTX = 2.48x equity (RFC §5: naive rule stays GREEN)."""
    run = "lim-real"
    sc, out = _real_risk_epoch(clean_db, r11, run, SEED_TIME + timedelta(minutes=5))
    assert len(out) == 1 and "counterparty" in out[0].payload["metrics"]
    assert "stress" not in out[0].payload["metrics"]  # not an hourly epoch

    eng = LimitEngine(stream_client=sc, dsn=clean_db, consumer_name="le-real")
    eng.initialize()
    res = eng.process_once()
    assert len(res.metrics) == 1 and res.breaches == []
    assert "stress.worst_loss_to_equity" in res.metrics[0].missing
    st = eng.current_status()
    assert Decimal(st["counterparty.max_exposure_to_equity"]["last_value"]).quantize(
        Decimal("0.01")) == Decimal("2.48")
    assert Decimal(st["counterparty.largest_share"]["last_value"]).quantize(
        Decimal("0.0001")) == Decimal("0.0908")
    assert Decimal(st["counterparty.hhi"]["last_value"]).quantize(
        Decimal("0.001")) == Decimal("0.187")
    assert Decimal(st["market_risk.nop_gross_to_equity"]["last_value"]).quantize(
        Decimal("0.01")) == Decimal("0.74")
    assert Decimal(st["liquidity.lcr"]["last_value"]) > Decimal("1.5")
    assert all(v["colour"] == "GREEN" for v in st.values())
    assert LimitStore(clean_db).latest_breaches(run) == {}


@pytest.mark.parametrize(
    "frozen, expected_ratio, colour, status",
    [
        ((), Decimal("0.25"), "GREEN", "GREEN"),
        (("assets:offshore_ftx",), Decimal("2.48"), "RED", "RED_PENDING_APPROVAL"),
    ],
)
def test_real_hourly_stress_metric_drives_stress_limit(
    clean_db: str, r11: redis.Redis, frozen: tuple[str, ...], expected_ratio: Decimal,
    colour: str, status: str,
) -> None:
    """Hourly epoch: the real StressProvider publishes `stress.worst_loss_to_equity` and the
    limit-engine evaluates it (seed ~0.248 GREEN; FTX frozen ~2.48 RED, ADR-0004/0006)."""
    run = "lim-stress-" + ("frozen" if frozen else "seed")
    sc, out = _real_risk_epoch(clean_db, r11, run, SEED_TIME + timedelta(hours=1), frozen=frozen)
    assert len(out) == 1 and out[0].hourly
    ratio = Decimal(out[0].payload["metrics"]["stress"]["worst_loss_to_equity"])
    assert ratio.quantize(Decimal("0.01")) == expected_ratio

    eng = LimitEngine(stream_client=sc, dsn=clean_db, consumer_name=f"le-{run}")
    eng.initialize()
    res = eng.process_once()
    assert "stress.worst_loss_to_equity" not in res.metrics[0].missing
    st = eng.current_status()["stress.worst_loss_to_equity"]
    assert Decimal(st["last_value"]) == ratio
    assert (st["colour"], st["status"]) == (colour, status)
    if colour == "RED":
        acts = action_rows(clean_db, run, "stress.worst_loss_to_equity")
        assert sorted((a["action_type"], a["status"]) for a in acts) == [
            ("alert", "NOTIFIED"),
            ("hedge_suggestion", "PENDING_APPROVAL"),
            ("stop_new_transfers", "PENDING_APPROVAL"),
        ]
        stop = next(a for a in acts if a["action_type"] == "stop_new_transfers")
        assert stop["target"] == "assets:offshore_ftx"
