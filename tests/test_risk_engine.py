"""Tests for the streaming risk-engine (Hafta 4): metrics stream + metric_snapshots.

Isolation: PostgreSQL `demoborsa_risk_test_engine`, Redis `redis://localhost:6379/7`
with run_id-scoped keys.
"""

from __future__ import annotations

import json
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
    STREAM_LEDGER_COMMITTED,
    STREAM_METRICS,
    STREAM_PRICES,
    StreamClient,
)
from risk.engine import (
    MetricContext,
    MetricOutput,
    PriceHistoryBuffer,
    RiskEngine,
    is_hour_boundary_crossing,
    main,
)
from risk.market_models import MarketRiskConfig
from risk.store import MetricStore, apply_week4_migrations

ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
ENGINE_DB_NAME = "demoborsa_risk_test_engine"
ENGINE_REDIS_URL = "redis://localhost:6379/7"
REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_PATH = REPO_ROOT / "seed.yaml"
LOCATIONS_PATH = REPO_ROOT / "config" / "locations.yaml"
PRICING_PATH = REPO_ROOT / "config" / "pricing.yaml"
SEED_TIME = datetime(2022, 11, 6, 0, 0, tzinfo=timezone.utc)

BASELINE_USDT = {
    "BTC": "100000",
    "ETH": "3000",
    "USDC": "1",
    "SOL": "200",
    "FTT": "20",
}


@pytest.fixture(scope="session")
def engine_db_dsn() -> str:
    return ensure_test_database(ADMIN_DSN, ENGINE_DB_NAME)


@pytest.fixture()
def seeded_engine_db(engine_db_dsn: str) -> str:
    apply_week4_migrations(engine_db_dsn)
    bootstrap_week2_accounts(engine_db_dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    with psycopg.connect(engine_db_dsn) as conn:
        conn.execute(
            """
            TRUNCATE TABLE
                metric_snapshots,
                price_snapshots,
                price_ticks,
                ledger_watermarks,
                internal_transfers,
                postings,
                journal_entries,
                accounts
            RESTART IDENTITY CASCADE
            """
        )
    bootstrap_week2_accounts(engine_db_dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    return engine_db_dsn


@pytest.fixture()
def redis_db7() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(ENGINE_REDIS_URL)
    client.flushdb()
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _Feeder:
    """Publishes deterministic price ticks, epoch_end and ledger_committed per epoch."""

    def __init__(self, sc: StreamClient) -> None:
        self.sc = sc
        self.batch_seq = 0
        self.prev_wm: datetime = SEED_TIME

    def epoch(self, e: datetime, *, btc_usdt: str = "100000", usdt_try: str = "35") -> None:
        prices = dict(BASELINE_USDT, BTC=btc_usdt)
        seq = int(e.timestamp())
        for i, (asset, px) in enumerate(sorted(prices.items())):
            self.sc.publish(
                STREAM_PRICES,
                EventEnvelope(
                    event_id=f"px-{asset}-{e.isoformat()}",
                    event_type="price_tick",
                    event_time=e,
                    source="sim",
                    seq=seq * 10 + i,
                    run_id=self.sc.run_id,
                    payload={"asset": asset, "quote_asset": "USDT", "price": px},
                ),
            )
        self.sc.publish(
            STREAM_PRICES,
            EventEnvelope(
                event_id=f"px-USDTTRY-{e.isoformat()}",
                event_type="price_tick",
                event_time=e,
                source="sim",
                seq=seq * 10 + 8,
                run_id=self.sc.run_id,
                payload={"asset": "USDT", "quote_asset": "TRY", "price": usdt_try},
            ),
        )
        self.sc.publish(
            STREAM_PRICES,
            EventEnvelope(
                event_id=f"epoch-{e.isoformat()}",
                event_type="epoch_end",
                event_time=e,
                source="sim",
                seq=seq * 10 + 9,
                run_id=self.sc.run_id,
                payload={"barrier_time": e.isoformat()},
            ),
        )
        self.batch_seq += 1
        self.sc.publish(
            STREAM_LEDGER_COMMITTED,
            EventEnvelope(
                event_id=f"lc-{self.batch_seq}",
                event_type="ledger_committed",
                event_time=e,
                source="ledger-writer",
                seq=self.batch_seq,
                run_id=self.sc.run_id,
                payload={
                    "batch_seq": self.batch_seq,
                    "prev_watermark": self.prev_wm.isoformat(),
                    "watermark": e.isoformat(),
                    "max_entry_id": 1,
                    "deltas": [],
                },
            ),
        )
        self.prev_wm = e


def _engine(
    dsn: str,
    r: redis.Redis,
    run_id: str,
    *,
    market_config: MarketRiskConfig | None = None,
) -> tuple[RiskEngine, StreamClient]:
    sc = StreamClient(redis_client=r, run_id=run_id)
    eng = RiskEngine(
        stream_client=sc,
        dsn=dsn,
        pricing_config_path=PRICING_PATH,
        market_config=market_config or MarketRiskConfig(min_observations=30, lookback_days=60),
        consumer_name=f"risk-{run_id}",
    )
    eng.initialize()
    return eng, sc


def _metrics_messages(r: redis.Redis, sc: StreamClient) -> list[EventEnvelope]:
    return [
        EventEnvelope.from_redis_fields(fields)
        for _id, fields in r.xrange(sc.stream_key(STREAM_METRICS))
    ]


def _seed_daily_history(eng: RiskEngine, end: datetime, days: int = 60) -> None:
    """Deterministic pre-scenario daily TRY closes for every seed asset."""
    base = {"BTC": 3500000, "ETH": 105000, "USDT": 35, "USDC": 35, "FTT": 700, "SOL": 7000}
    for k, (asset, p0) in enumerate(sorted(base.items())):
        for d in range(days, 0, -1):
            wiggle = Decimal(((d * 7 + k * 13) % 11) - 5) / Decimal(200)
            eng.price_history.record(
                asset, end - timedelta(days=d), Decimal(p0) * (Decimal(1) + wiggle)
            )


def _row_count(dsn: str, run_id: str) -> int:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM metric_snapshots WHERE run_id = %s", (run_id,)
        ).fetchone()
    return int(row[0]) if row else 0


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_epoch_publishes_single_metrics_message_and_persists_rows(
    seeded_engine_db: str, redis_db7: redis.Redis
) -> None:
    eng, sc = _engine(seeded_engine_db, redis_db7, "re-epoch")
    feeder = _Feeder(sc)
    e1 = datetime(2022, 11, 8, 12, 1, tzinfo=timezone.utc)
    feeder.epoch(e1)

    results = eng.process_once()
    assert [r.as_of for r in results] == [e1]
    res = results[0]
    assert res.hourly is False
    assert set(res.inserted_kinds) == {"valuation", "net_open_position"}

    msgs = _metrics_messages(redis_db7, sc)
    assert len(msgs) == 1
    env = msgs[0]
    assert env.event_type == "metrics"
    assert env.event_id == f"metrics:re-epoch:{e1.isoformat()}"
    assert env.event_time == e1
    assert env.source == "risk-engine"
    p = env.payload
    assert p == res.payload
    assert p["as_of"] == e1.isoformat()
    assert p["run_id"] == "re-epoch"
    assert p["ledger_watermark"] == e1.isoformat()
    assert p["kinds"] == ["net_open_position", "valuation"]
    assert p["hourly"] is False
    assert p["stale"] is False and p["stale_inputs"] == []
    assert isinstance(p["price_snapshot_id"], int)
    nop = p["metrics"]["net_open_position"]
    assert Decimal(nop["positions"]["BTC"]["qty"]) == Decimal("10")
    assert Decimal(nop["positions"]["BTC"]["exposure_try"]) == Decimal("35000000")
    assert Decimal(nop["base_currency_try"]) == Decimal("20000000")
    assert Decimal(p["metrics"]["valuation"]["house_equity_try"]) == Decimal("77750000")

    rows = MetricStore(seeded_engine_db).fetch_metric_rows("re-epoch", e1)
    assert [r["kind"] for r in rows] == ["net_open_position", "valuation"]
    for row in rows:
        assert row["price_snapshot_id"] == p["price_snapshot_id"]
        assert row["ledger_watermark"] == e1
        assert row["max_entry_id"] == 1
        assert row["payload"] == p["metrics"][row["kind"]]
    with psycopg.connect(seeded_engine_db) as conn:
        prices = conn.execute(
            "SELECT prices FROM price_snapshots WHERE id = %s", (p["price_snapshot_id"],)
        ).fetchone()[0]
    assert prices["BTC/USDT"]["price"] == "100000"
    assert prices["USDT/TRY"]["price"] == "35"


def test_reprocessing_same_epoch_is_idempotent_and_republishes_persisted_payload(
    seeded_engine_db: str, redis_db7: redis.Redis
) -> None:
    eng, sc = _engine(seeded_engine_db, redis_db7, "re-idem")
    e1 = datetime(2022, 11, 8, 12, 1, tzinfo=timezone.utc)
    _Feeder(sc).epoch(e1)
    first = eng.process_once()[0]
    snapshot = eng.valuation.latest_snapshot
    assert snapshot is not None
    assert _row_count(seeded_engine_db, "re-idem") == 2

    # Same epoch again (e.g. redelivery after restart): no new rows, same content.
    again = eng.process_snapshot(snapshot)
    assert again.inserted_kinds == ()
    assert again.payload == first.payload
    assert _row_count(seeded_engine_db, "re-idem") == 2

    # A fresh engine on the same run_id (restart) recomputing E1 also changes nothing.
    eng2, _ = _engine(seeded_engine_db, redis_db7, "re-idem")
    third = eng2.process_snapshot(snapshot)
    assert third.inserted_kinds == ()
    assert third.payload == first.payload

    msgs = _metrics_messages(redis_db7, sc)
    assert len(msgs) == 3
    assert {m.event_id for m in msgs} == {f"metrics:re-idem:{e1.isoformat()}"}
    assert all(m.payload == first.payload for m in msgs)

    # Price snapshot is deduplicated by content hash.
    with psycopg.connect(seeded_engine_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM price_snapshots").fetchone()[0] == 1


def test_hourly_market_risk_only_on_hour_boundary_by_watermark(
    seeded_engine_db: str, redis_db7: redis.Redis
) -> None:
    eng, sc = _engine(seeded_engine_db, redis_db7, "re-hourly")
    epochs = [datetime(2022, 11, 8, 12, m, tzinfo=timezone.utc) for m in (57, 58, 59)]
    epochs.append(datetime(2022, 11, 8, 13, 0, tzinfo=timezone.utc))
    epochs.append(datetime(2022, 11, 8, 13, 1, tzinfo=timezone.utc))
    _seed_daily_history(eng, epochs[0].replace(hour=0, minute=0))
    feeder = _Feeder(sc)
    for e in epochs:
        feeder.epoch(e)

    results = eng.process_once(count=1000)
    assert [r.as_of for r in results] == epochs
    assert [r.hourly for r in results] == [False, False, False, True, False]

    hourly = results[3].payload
    assert hourly["kinds"] == ["market_risk", "net_open_position", "valuation"]
    mr = hourly["metrics"]["market_risk"]
    assert set(mr["var"]) == {"historical", "parametric", "parametric_ewma"}
    for method in mr["var"].values():
        assert method["insufficient_data"] is False
        assert Decimal(method["exposure_try"]) == Decimal("57750000")
        assert Decimal(method["es_try"]) >= Decimal(method["var_try"]) > 0
    assert results[4].payload["last_hourly_as_of"] == epochs[3].isoformat()
    assert "market_risk" not in results[4].payload["metrics"]

    with psycopg.connect(seeded_engine_db) as conn:
        kinds = conn.execute(
            "SELECT as_of FROM metric_snapshots WHERE run_id = %s AND kind = 'market_risk'",
            ("re-hourly",),
        ).fetchall()
    assert [k[0] for k in kinds] == [epochs[3]]


def test_hour_boundary_rule_for_live_heartbeats() -> None:
    t = datetime(2022, 11, 8, 13, 0, tzinfo=timezone.utc)
    assert is_hour_boundary_crossing(t, None) is True
    assert is_hour_boundary_crossing(t + timedelta(minutes=1), None) is False
    assert is_hour_boundary_crossing(
        t + timedelta(milliseconds=300), t - timedelta(milliseconds=200)
    ) is True
    assert is_hour_boundary_crossing(
        t + timedelta(milliseconds=800), t + timedelta(milliseconds=300)
    ) is False


def test_dual_write_order_pg_before_xadd_and_crash_recovery(
    seeded_engine_db: str, redis_db7: redis.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    eng, sc = _engine(seeded_engine_db, redis_db7, "re-order")
    e1 = datetime(2022, 11, 8, 12, 1, tzinfo=timezone.utc)
    _Feeder(sc).epoch(e1)

    calls: list[str] = []
    orig_persist = eng.store.persist_epoch
    orig_publish = sc.publish
    crash = {"armed": True}

    def persist(**kwargs: Any) -> Any:
        calls.append("pg")
        return orig_persist(**kwargs)

    def publish(stream: str, envelope: EventEnvelope) -> str:
        if stream == STREAM_METRICS:
            calls.append("xadd")
            if crash["armed"]:
                crash["armed"] = False
                raise redis.ConnectionError("simulated crash between COMMIT and XADD")
        return orig_publish(stream, envelope)

    monkeypatch.setattr(eng.store, "persist_epoch", persist)
    monkeypatch.setattr(sc, "publish", publish)

    with pytest.raises(redis.ConnectionError):
        eng.process_once()
    assert calls == ["pg", "xadd"]
    assert _row_count(seeded_engine_db, "re-order") == 2  # committed before XADD
    assert _metrics_messages(redis_db7, sc) == []

    snapshot = eng.valuation.latest_snapshot
    assert snapshot is not None
    retry = eng.process_snapshot(snapshot)
    assert calls == ["pg", "xadd", "pg", "xadd"]
    assert retry.inserted_kinds == ()
    msgs = _metrics_messages(redis_db7, sc)
    assert len(msgs) == 1 and msgs[0].payload["as_of"] == e1.isoformat()


def test_two_runs_are_deterministic(seeded_engine_db: str, redis_db7: redis.Redis) -> None:
    epochs = [
        datetime(2022, 11, 8, 12, 58, tzinfo=timezone.utc),
        datetime(2022, 11, 8, 12, 59, tzinfo=timezone.utc),
        datetime(2022, 11, 8, 13, 0, tzinfo=timezone.utc),
        datetime(2022, 11, 8, 13, 1, tzinfo=timezone.utc),
    ]
    btc = ["100000", "97000", "91000", "93000"]
    payloads: dict[str, list[dict[str, Any]]] = {}
    for run_id in ("re-det-a", "re-det-b"):
        eng, sc = _engine(seeded_engine_db, redis_db7, run_id)
        _seed_daily_history(eng, epochs[0].replace(hour=0, minute=0))
        feeder = _Feeder(sc)
        for e, px in zip(epochs, btc):
            feeder.epoch(e, btc_usdt=px)
        eng.process_once(count=1000)
        payloads[run_id] = [
            {k: v for k, v in m.payload.items() if k != "run_id"}
            for m in _metrics_messages(redis_db7, sc)
        ]
    a, b = payloads["re-det-a"], payloads["re-det-b"]
    assert len(a) == 4
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    store = MetricStore(seeded_engine_db)
    rows_a = [(r["as_of"], r["kind"], r["payload"]) for r in store.fetch_metric_rows("re-det-a")]
    rows_b = [(r["as_of"], r["kind"], r["payload"]) for r in store.fetch_metric_rows("re-det-b")]
    assert rows_a == rows_b
    # BTC fell 9% by 13:00 -> lower BTC exposure than at 12:58.
    assert Decimal(
        a[2]["metrics"]["net_open_position"]["positions"]["BTC"]["exposure_try"]
    ) == Decimal("31850000")


def test_custom_provider_plugs_in_and_stale_propagates(
    seeded_engine_db: str, redis_db7: redis.Redis
) -> None:
    eng, sc = _engine(seeded_engine_db, redis_db7, "re-plugin")

    class DummyLcr:
        name = "lcr"
        schedule = "epoch"

        def compute(self, ctx: MetricContext) -> MetricOutput:
            return MetricOutput(
                payload={"ratio": "1.25", "as_of_minute": ctx.as_of.minute},
                stale_inputs=frozenset({"bank_feed"}),
            )

    eng.register_provider(DummyLcr())
    with pytest.raises(ValueError):
        eng.register_provider(DummyLcr())

    e1 = datetime(2022, 11, 8, 12, 1, tzinfo=timezone.utc)
    _Feeder(sc).epoch(e1)
    res = eng.process_once()[0]
    assert res.payload["metrics"]["lcr"] == {"as_of_minute": 1, "ratio": "1.25"}
    assert res.payload["stale_inputs"] == ["bank_feed"]
    assert res.payload["stale"] is True
    rows = MetricStore(seeded_engine_db).fetch_metric_rows("re-plugin", e1)
    lcr = [r for r in rows if r["kind"] == "lcr"][0]
    assert lcr["stale_inputs"] == ["bank_feed"]


def test_price_history_buffer_keeps_last_close_per_bucket_and_trims() -> None:
    buf = PriceHistoryBuffer(sample_period_minutes=1440, lookback_days=3)
    d0 = datetime(2022, 1, 1, tzinfo=timezone.utc)
    buf.record("btc", d0 + timedelta(hours=1), Decimal("10"))
    buf.record("BTC", d0 + timedelta(hours=5), Decimal("11"))
    buf.record("BTC", d0 + timedelta(hours=3), Decimal("99"))  # older, ignored
    buf.record("TRY", d0, Decimal("1"))  # base currency ignored
    assert buf.series("BTC") == [(d0 + timedelta(hours=5), Decimal("11"))]
    assert "TRY" not in buf.as_mapping()
    for d in range(1, 10):
        buf.record("BTC", d0 + timedelta(days=d), Decimal(d))
    buf.trim(d0 + timedelta(days=9))
    assert len(buf) == 6  # buckets ending within lookback + 2 days


def test_cli_once_processes_available_epochs(
    seeded_engine_db: str, redis_db7: redis.Redis
) -> None:
    sc = StreamClient(redis_client=redis_db7, run_id="re-cli")
    e1 = datetime(2022, 11, 8, 13, 0, tzinfo=timezone.utc)
    _Feeder(sc).epoch(e1)
    main(
        [
            "--dsn",
            seeded_engine_db,
            "--redis-url",
            ENGINE_REDIS_URL,
            "--run-id",
            "re-cli",
            "--market-risk-profile",
            "replay",
            "--once",
        ]
    )
    msgs = _metrics_messages(redis_db7, sc)
    assert len(msgs) == 1
    p = msgs[0].payload
    assert p["hourly"] is True
    mr = p["metrics"]["market_risk"]
    assert mr["config"]["sample_period_minutes"] == 60
    assert mr["var"]["historical"]["insufficient_data"] is True  # no pre-history in replay
