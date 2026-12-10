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
    CG_RISK,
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


def _reset_engine_db(dsn: str) -> None:
    apply_week4_migrations(dsn)
    bootstrap_week2_accounts(dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    with psycopg.connect(dsn) as conn:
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
    bootstrap_week2_accounts(dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)


@pytest.fixture()
def seeded_engine_db(engine_db_dsn: str) -> str:
    _reset_engine_db(engine_db_dsn)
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

    def epoch(
        self,
        e: datetime,
        *,
        btc_usdt: str = "100000",
        usdt_try: str = "35",
        deltas: list[dict[str, str]] | None = None,
        max_entry_id: int = 1,
        publish_prices: bool = True,
        publish_ledger: bool = True,
    ) -> None:
        if publish_prices:
            self._prices(e, btc_usdt=btc_usdt, usdt_try=usdt_try)
        if publish_ledger:
            self._ledger(e, deltas=deltas, max_entry_id=max_entry_id)

    def _prices(self, e: datetime, *, btc_usdt: str, usdt_try: str) -> None:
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

    def _ledger(
        self, e: datetime, *, deltas: list[dict[str, str]] | None, max_entry_id: int
    ) -> None:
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
                    "max_entry_id": max_entry_id,
                    "deltas": deltas or [],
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
    assert set(res.inserted_kinds) == {
        "valuation", "net_open_position", "lcr", "slippage", "counterparty"
    }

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
    assert p["kinds"] == ["counterparty", "lcr", "net_open_position", "slippage", "valuation"]
    assert p["hourly"] is False
    assert p["stale"] is False and p["stale_inputs"] == []
    assert isinstance(p["price_snapshot_id"], int)
    nop = p["metrics"]["net_open_position"]
    assert Decimal(nop["positions"]["BTC"]["qty"]) == Decimal("10")
    assert Decimal(nop["positions"]["BTC"]["exposure_try"]) == Decimal("35000000")
    assert Decimal(nop["base_currency_try"]) == Decimal("20000000")
    assert Decimal(p["metrics"]["valuation"]["house_equity_try"]) == Decimal("77750000")

    rows = MetricStore(seeded_engine_db).fetch_metric_rows("re-epoch", e1)
    assert [r["kind"] for r in rows] == [
        "counterparty", "lcr", "net_open_position", "slippage", "valuation"
    ]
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
    assert _row_count(seeded_engine_db, "re-idem") == 5

    # Same epoch again (e.g. redelivery after restart): no new rows, same content.
    again = eng.process_snapshot(snapshot)
    assert again.inserted_kinds == ()
    assert again.payload == first.payload
    assert _row_count(seeded_engine_db, "re-idem") == 5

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
    assert hourly["kinds"] == [
        "counterparty", "lcr", "market_risk", "net_open_position", "slippage", "stress",
        "valuation",
    ]
    mr = hourly["metrics"]["market_risk"]
    assert set(mr["var"]) == {"historical", "parametric", "parametric_ewma"}
    for method in mr["var"].values():
        assert method["insufficient_data"] is False
        assert Decimal(method["exposure_try"]) == Decimal("57750000")
        assert Decimal(method["es_try"]) >= Decimal(method["var_try"]) > 0
    assert results[4].payload["last_hourly_as_of"] == epochs[3].isoformat()
    assert "market_risk" not in results[4].payload["metrics"]
    assert "stress" not in results[4].payload["metrics"]
    assert Decimal(hourly["metrics"]["stress"]["worst_loss_to_equity"]) > 0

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
    assert _row_count(seeded_engine_db, "re-order") == 5  # committed before XADD
    assert _metrics_messages(redis_db7, sc) == []

    # The failed epoch stays pending and its stream entries un-acked: the next call
    # retries it (PG no-op, XADD succeeds) and only then XACKs.
    assert eng.valuation.latest_snapshot is None
    assert redis_db7.xpending(sc.stream_key(STREAM_PRICES), CG_RISK)["pending"] > 0
    retry = eng.process_once()
    assert [r.as_of for r in retry] == [e1]
    assert calls == ["pg", "xadd", "pg", "xadd"]
    assert retry[0].inserted_kinds == ()
    msgs = _metrics_messages(redis_db7, sc)
    assert len(msgs) == 1 and msgs[0].payload["as_of"] == e1.isoformat()
    assert redis_db7.xpending(sc.stream_key(STREAM_PRICES), CG_RISK)["pending"] == 0
    assert redis_db7.xpending(sc.stream_key(STREAM_LEDGER_COMMITTED), CG_RISK)["pending"] == 0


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

    class DummyPlugin:
        name = "dummy_plugin"
        schedule = "epoch"

        def compute(self, ctx: MetricContext) -> MetricOutput:
            return MetricOutput(
                payload={"ratio": "1.25", "as_of_minute": ctx.as_of.minute},
                stale_inputs=frozenset({"bank_feed"}),
            )

    eng.register_provider(DummyPlugin())
    with pytest.raises(ValueError):
        eng.register_provider(DummyPlugin())

    e1 = datetime(2022, 11, 8, 12, 1, tzinfo=timezone.utc)
    _Feeder(sc).epoch(e1)
    res = eng.process_once()[0]
    assert res.payload["metrics"]["dummy_plugin"] == {"as_of_minute": 1, "ratio": "1.25"}
    assert res.payload["stale_inputs"] == ["bank_feed"]
    assert res.payload["stale"] is True
    rows = MetricStore(seeded_engine_db).fetch_metric_rows("re-plugin", e1)
    plug = [r for r in rows if r["kind"] == "dummy_plugin"][0]
    assert plug["stale_inputs"] == ["bank_feed"]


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


# ---------------------------------------------------------------------------
# Liquidity providers (lcr, slippage)
# ---------------------------------------------------------------------------


def test_epoch_includes_lcr_and_slippage_kinds(
    seeded_engine_db: str, redis_db7: redis.Redis
) -> None:
    eng, sc = _engine(seeded_engine_db, redis_db7, "re-liq")
    e1 = datetime(2022, 11, 8, 12, 1, tzinfo=timezone.utc)
    _Feeder(sc).epoch(e1)
    res = eng.process_once()[0]
    eng.close()

    lcr = res.payload["metrics"]["lcr"]
    assert lcr["open_transfers_source"] == "postgres"
    assert lcr["as_of"] == e1.isoformat()
    assert Decimal(lcr["lcr"]) > 0
    assert lcr["band"] in {"green", "yellow", "red"}
    assert lcr["frozen_counterparties"] == []
    assert Decimal(lcr["customer_liabilities_try"]) == Decimal("2043000000")

    slip = res.payload["metrics"]["slippage"]
    assert slip["usdt_try"] == "35"
    assert slip["liquidity_multiplier"] == "1"
    btc = slip["assets"]["BTC"]
    assert btc["book_kind"] == "synthetic"
    assert btc["quote_asset"] == "USDT"
    assert Decimal(btc["position"]["mid"]) == Decimal("100000")
    assert btc["position"]["side"] == "sell"
    assert Decimal(btc["position"]["requested_qty"]) == Decimal("10")
    assert Decimal(btc["position"]["cost_try"]) > 0
    usdt = slip["assets"]["USDT"]
    assert usdt["quote_asset"] == "TRY" and Decimal(usdt["position"]["mid"]) == Decimal("35")
    sol = slip["assets"]["SOL"]
    assert sol["position"] is None  # house is flat in SOL
    assert Decimal(sol["stress_notional"]["notional_try"]) == Decimal("10000000")
    total = sum(
        Decimal(a["position"]["cost_try"])
        for a in slip["assets"].values()
        if a["position"] is not None
    )
    assert Decimal(slip["total_position_cost_try"]) == total

    rows = {r["kind"]: r for r in MetricStore(seeded_engine_db).fetch_metric_rows("re-liq", e1)}
    assert rows["lcr"]["payload"] == lcr
    assert rows["slippage"]["payload"] == slip


def _run_akis_c(
    dsn: str, r: redis.Redis, run_id: str, *, one_batch: bool = False
) -> list[dict[str, Any]]:
    """Pre-transfer epoch, transfer initiated, waiting, then OVERDUE (expected_by passed).

    Returns `[{"lcr": ..., "valuation": ...}, ...]` per epoch. With `one_batch=True` all
    four epochs are published first and consumed by a single `process_once`.
    """
    from ledger.models import JournalEntrySpec, PostingSpec
    from ledger.repository import LedgerRepository

    eng, sc = _engine(dsn, r, run_id)
    feeder = _Feeder(sc)
    t_pre = datetime(2022, 11, 8, 12, 0, tzinfo=timezone.utc)
    t0 = datetime(2022, 11, 8, 12, 1, tzinfo=timezone.utc)
    results = []

    def step() -> None:
        if not one_batch:
            results.extend(eng.process_once())

    feeder.epoch(t_pre)
    step()

    corr = f"{run_id}-ftx-withdraw"
    entry = LedgerRepository(dsn=dsn).record_entry(
        JournalEntrySpec(
            idempotency_key=f"sim:{corr}",
            entry_type="internal_transfer_initiated",
            event_time=t0,
            postings=[
                PostingSpec("assets:offshore_ftx", "USDT", Decimal("-3000000")),
                PostingSpec("assets:in_transit:offshore_ftx", "USDT", Decimal("3000000")),
            ],
        )
    )
    with psycopg.connect(dsn) as conn:
        conn.execute(
            """
            INSERT INTO internal_transfers (
                correlation_id, source_account_code, dest_account_code,
                in_transit_account_code, counterparty_ref, asset, amount, status,
                initiated_at, expected_by, initiated_entry_id
            ) VALUES (%s, 'assets:offshore_ftx', 'assets:hot_wallet',
                      'assets:in_transit:offshore_ftx', 'assets:offshore_ftx', 'USDT',
                      3000000, 'INITIATED', %s, %s, %s)
            """,
            (corr, t0, t0 + timedelta(minutes=30), entry.entry_id),
        )
    feeder.epoch(
        t0,
        deltas=[
            {"account": "assets:offshore_ftx", "asset": "USDT", "amount": "-3000000"},
            {"account": "assets:in_transit:offshore_ftx", "asset": "USDT", "amount": "3000000"},
        ],
        max_entry_id=entry.entry_id,
    )
    step()
    for minutes in (10, 31):
        feeder.epoch(t0 + timedelta(minutes=minutes), max_entry_id=entry.entry_id)
        step()
    if one_batch:
        results.extend(eng.process_once(count=1000))
    eng.close()
    assert [x.as_of for x in results] == [
        t_pre, t0, t0 + timedelta(minutes=10), t0 + timedelta(minutes=31)
    ]
    return [
        {k: x.payload["metrics"][k] for k in ("lcr", "valuation", "net_open_position")}
        for x in results
    ]


def test_overdue_transfer_freezes_offshore_ftx_and_lowers_lcr_akis_c(
    seeded_engine_db: str, redis_db7: redis.Redis
) -> None:
    pre, initiated, waiting, late = (
        x["lcr"] for x in _run_akis_c(seeded_engine_db, redis_db7, "re-akisc")
    )

    assert pre["frozen_counterparties"] == [] and pre["expected_arrivals"] == []
    # FR-1.4: 105M TRY moved to in_transit counts 0 in H while still expected.
    assert Decimal(waiting["in_transit_try"]) == Decimal("105000000")
    assert [a["correlation_id"] for a in waiting["expected_arrivals"]] == ["re-akisc-ftx-withdraw"]
    assert waiting["overdue"] == [] and waiting["frozen_counterparties"] == []
    assert Decimal(waiting["lcr"]) < Decimal(pre["lcr"])
    assert initiated["lcr"] == waiting["lcr"]

    # Akış C: past expected_by -> OVERDUE, offshore_ftx frozen, LCR drops further.
    assert late["expected_arrivals"] == []
    assert [o["correlation_id"] for o in late["overdue"]] == ["re-akisc-ftx-withdraw"]
    assert late["overdue"][0]["overdue_seconds"] == 60
    assert late["frozen_counterparties"] == ["assets:offshore_ftx"]
    ftx = late["by_location"]["assets:offshore_ftx"]
    assert ftx["access"]["status"] == "frozen"
    assert Decimal(ftx["liquid_try"]) == 0
    assert Decimal(late["lcr"]) < Decimal(waiting["lcr"])


def test_akis_c_lcr_is_deterministic_across_runs(
    seeded_engine_db: str, redis_db7: redis.Redis
) -> None:
    a = _run_akis_c(seeded_engine_db, redis_db7, "re-akisc-a")
    _reset_engine_db(seeded_engine_db)  # second run starts from the same seed ledger
    b = _run_akis_c(seeded_engine_db, redis_db7, "re-akisc-b")

    def norm(p: dict[str, Any]) -> str:
        text = json.dumps(p, sort_keys=True)
        return text.replace("re-akisc-a", "RUN").replace("re-akisc-b", "RUN")

    assert Decimal(a[-1]["lcr"]["lcr"]) < Decimal(a[0]["lcr"]["lcr"])

    assert [norm(x) for x in a] == [norm(x) for x in b]


def test_lcr_provider_without_dsn_and_default_providers_pg_free() -> None:
    from types import SimpleNamespace

    from risk.engine import default_providers
    from risk.providers_liquidity import LcrProvider
    from valuation.models import ValuationSnapshot

    names = [p.name for p in default_providers(dsn=None)]
    assert names == [
        "valuation", "net_open_position", "market_risk", "lcr", "slippage", "counterparty",
        "stress",
    ]

    as_of = datetime(2022, 11, 8, 12, 0, tzinfo=timezone.utc)
    provider = LcrProvider(dsn=None)
    assert provider.open_transfers(as_of) == ([], "none")
    snap = ValuationSnapshot(
        as_of=as_of,
        ledger_watermark=as_of,
        max_entry_id=0,
        total_assets_try=Decimal("0"),
        customer_liabilities_try=Decimal("0"),
        house_equity_try=Decimal("0"),
        by_location={},
        by_asset={},
        by_counterparty={},
    )
    ctx = SimpleNamespace(
        as_of=as_of, snapshot=snap, mtm=SimpleNamespace(get_account_balances=lambda: [])
    )
    out = provider.compute(ctx)  # type: ignore[arg-type]
    assert out.payload["open_transfers_source"] == "none"
    assert out.payload["lcr"] is None


def _slippage_ctx(as_of: datetime) -> Any:
    from types import SimpleNamespace

    from valuation.models import AssetValuation, PricePoint, ValuationSnapshot

    def av(asset: str, qty: str, px: str) -> AssetValuation:
        q, p = Decimal(qty), Decimal(px)
        return AssetValuation(
            asset=asset, price_try=p, assets_qty=q, assets_try=q * p,
            liabilities_qty=Decimal("0"), liabilities_try=Decimal("0"),
            house_equity_qty=q, house_equity_try=q * p,
            net_open_position_qty=q, net_open_position_try=q * p,
        )

    snap = ValuationSnapshot(
        as_of=as_of,
        ledger_watermark=as_of,
        max_entry_id=0,
        total_assets_try=Decimal("0"),
        customer_liabilities_try=Decimal("0"),
        house_equity_try=Decimal("0"),
        by_location={},
        by_asset={"BTC": av("BTC", "-2", "3500000"), "TRY": av("TRY", "5", "1")},
        by_counterparty={},
        prices_used={"USDT/TRY": PricePoint("USDT", "TRY", Decimal("35"), as_of)},
    )
    return SimpleNamespace(as_of=as_of, snapshot=snap)


def test_slippage_live_book_cache_fallback_and_liquidity_multiplier() -> None:
    from ingest.clients import OrderBookDepth
    from risk.providers_liquidity import LatestOrderBookCache, SlippageProvider

    as_of = datetime(2022, 11, 8, 12, 0, tzinfo=timezone.utc)
    ctx = _slippage_ctx(as_of)

    calm = SlippageProvider(stress_notional_try=None).compute(ctx).payload
    crisis = SlippageProvider(liquidity_multiplier="0.25", stress_notional_try=None).compute(ctx)
    btc_calm = calm["assets"]["BTC"]["position"]
    assert btc_calm["side"] == "buy"  # short position is covered by buying
    assert Decimal(btc_calm["requested_qty"]) == Decimal("2")
    assert "TRY" not in calm["assets"]
    assert Decimal(crisis.payload["assets"]["BTC"]["position"]["cost_try"]) > Decimal(
        btc_calm["cost_try"]
    )

    book = OrderBookDepth(
        source="binance",
        asset="BTC",
        quote_asset="USDT",
        event_time=as_of - timedelta(seconds=5),
        bids=[(Decimal("99990"), Decimal("5"))],
        asks=[(Decimal("100010"), Decimal("1")), (Decimal("100100"), Decimal("5"))],
    )
    fetched: list[str] = []

    def fetch(asset: str) -> OrderBookDepth | None:
        fetched.append(asset)
        return book if asset == "BTC" else None

    cache = LatestOrderBookCache(fetch, max_age=timedelta(seconds=30))
    live = SlippageProvider(order_book_source=cache, stress_notional_try=None).compute(ctx)
    pos = live.payload["assets"]["BTC"]
    assert pos["book_kind"] == "live" and pos["book_source"] == "binance"
    # buy 2 BTC: 1 @ 100010 + 1 @ 100100, mid 100000 -> cost 110 USDT = 3850 TRY
    assert Decimal(pos["position"]["cost_try"]) == Decimal("3850")
    assert fetched == ["BTC"]

    stale_cache = LatestOrderBookCache(max_age=timedelta(seconds=1))
    stale_cache.update(book)
    fallback = SlippageProvider(order_book_source=stale_cache).compute(ctx)
    assert fallback.payload["assets"]["BTC"]["book_kind"] == "synthetic"


def test_akis_c_one_batch_equals_one_epoch_per_call(
    seeded_engine_db: str, redis_db7: redis.Redis
) -> None:
    """Regression (NFR-3): metrics must not depend on how many messages one read returns."""
    per_call = _run_akis_c(seeded_engine_db, redis_db7, "re-batch-a")
    _reset_engine_db(seeded_engine_db)
    one_batch = _run_akis_c(seeded_engine_db, redis_db7, "re-batch-b", one_batch=True)

    def norm(p: Any) -> str:
        text = json.dumps(p, sort_keys=True)
        return text.replace("re-batch-a", "RUN").replace("re-batch-b", "RUN")

    assert [norm(x) for x in per_call] == [norm(x) for x in one_batch]
    # The pre-transfer epoch must not see the later in_transit delta.
    pre = one_batch[0]["lcr"]
    assert Decimal(pre["in_transit_try"]) == 0
    assert Decimal(one_batch[2]["lcr"]["in_transit_try"]) == Decimal("105000000")


_W_DELTAS = [
    {"account": "assets:hot_wallet", "asset": "BTC", "amount": "-0.5"},
    {"account": "liabilities:customer_pool", "asset": "BTC", "amount": "0.5"},
]


def _valuation_only(dsn: str, r: redis.Redis, run_id: str, mode: str) -> list[dict[str, Any]]:
    from valuation.service import ValuationService

    sc = StreamClient(redis_client=r, run_id=run_id)
    svc = ValuationService(stream_client=sc, dsn=dsn, pricing_config_path=PRICING_PATH)
    svc.initialize()
    feeder = _Feeder(sc)
    e1 = datetime(2022, 11, 8, 12, 1, tzinfo=timezone.utc)
    e2 = datetime(2022, 11, 8, 12, 2, tzinfo=timezone.utc)
    snaps = []
    if mode == "per_call":
        feeder.epoch(e1)
        snaps += svc.process_once()
        feeder.epoch(e2, btc_usdt="90000", deltas=_W_DELTAS)
        snaps += svc.process_once()
    elif mode == "one_batch":
        feeder.epoch(e1)
        feeder.epoch(e2, btc_usdt="90000", deltas=_W_DELTAS)
        snaps += svc.process_once(count=1000)
    else:  # ledger runs ahead of prices: E2's batch is read before E2's price barrier
        feeder.epoch(e1)
        feeder.epoch(e2, deltas=_W_DELTAS, publish_prices=False)
        snaps += svc.process_once(count=1000)
        assert [s.as_of for s in snaps] == [e1]
        feeder.epoch(e2, btc_usdt="90000", publish_ledger=False)
        snaps += svc.process_once(count=1000)
    assert [s.as_of for s in snaps] == [e1, e2]
    assert r.xpending(sc.stream_key(STREAM_LEDGER_COMMITTED), CG_RISK)["pending"] == 0
    return [s.to_dict() for s in snaps]


def test_valuation_service_two_epochs_in_one_batch_are_batch_size_independent(
    seeded_engine_db: str, redis_db7: redis.Redis
) -> None:
    per_call = _valuation_only(seeded_engine_db, redis_db7, "val-a", "per_call")
    one_batch = _valuation_only(seeded_engine_db, redis_db7, "val-b", "one_batch")
    ledger_ahead = _valuation_only(seeded_engine_db, redis_db7, "val-c", "ledger_ahead")
    assert per_call == one_batch == ledger_ahead

    e1_btc, e2_btc = per_call[0]["by_asset"]["BTC"], per_call[1]["by_asset"]["BTC"]
    assert Decimal(e1_btc["liabilities_qty"]) == Decimal("300")  # withdrawal not yet seen
    assert Decimal(e2_btc["liabilities_qty"]) == Decimal("299.5")
    assert Decimal(e1_btc["price_try"]) == Decimal("3500000")
    assert Decimal(e2_btc["price_try"]) == Decimal("3150000")
