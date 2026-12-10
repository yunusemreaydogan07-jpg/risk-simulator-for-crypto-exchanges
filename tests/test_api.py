"""Week 4 read-only API (FR-8.1, NFR-12): /health, prices, metrics, risk views, balance sheet.

Isolation: PostgreSQL `demoborsa_risk_test_api`, Redis `redis://localhost:6379/8` with a
run_id-scoped key space (`apitest:*`).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
import redis
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from api.app import create_app, jsonable, read_only_dsn
from events.envelope import EventEnvelope
from events.migrations import bootstrap_week2_accounts, ensure_test_database
from events.streams import (
    CG_RISK,
    PX_LAST_KEY,
    STREAM_PRICES,
    StreamClient,
    scoped_key,
)
from risk.store import MetricRow, MetricStore, apply_week4_migrations
from valuation.models import PricePoint

ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
API_DB_NAME = "demoborsa_risk_test_api"
API_REDIS_URL = "redis://localhost:6379/8"
RUN_ID = "apitest"
REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_PATH = REPO_ROOT / "seed.yaml"
LOCATIONS_PATH = REPO_ROOT / "config" / "locations.yaml"

SEED_TIME = datetime(2022, 11, 6, 0, 0, tzinfo=timezone.utc)
T = SEED_TIME + timedelta(hours=1)
T_PREV = T - timedelta(minutes=1)

USDT_PRICES = {
    ("BTC", "USDT"): "100000",
    ("ETH", "USDT"): "3000",
    ("SOL", "USDT"): "200",
    ("USDC", "USDT"): "1",
    ("FTT", "USDT"): "20",
    ("USDT", "TRY"): "35",
}


@pytest.fixture(scope="module")
def api_dsn() -> str:
    return ensure_test_database(ADMIN_DSN, API_DB_NAME)


@pytest.fixture()
def seeded_db(api_dsn: str) -> str:
    bootstrap_week2_accounts(api_dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    apply_week4_migrations(api_dsn)
    with psycopg.connect(api_dsn) as conn:
        conn.execute(
            """
            TRUNCATE TABLE metric_snapshots, price_snapshots, price_ticks, ledger_watermarks,
                internal_transfers, postings, journal_entries, accounts
            RESTART IDENTITY CASCADE
            """
        )
    bootstrap_week2_accounts(api_dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    with psycopg.connect(api_dsn) as conn:
        max_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM journal_entries").fetchone()[0]
        conn.execute(
            """
            INSERT INTO ledger_watermarks (stream_scope, batch_seq, watermark, max_entry_id)
            VALUES (%s, 3, %s, %s)
            """,
            (RUN_ID, T, max_id),
        )
    return api_dsn


@pytest.fixture()
def redis_client() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(API_REDIS_URL)
    client.flushdb()
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


def _price_points(at: datetime) -> list[PricePoint]:
    return [
        PricePoint(asset=a, quote_asset=q, price=Decimal(p), event_time=at, seq=1, source="test")
        for (a, q), p in USDT_PRICES.items()
    ]


def _write_px_last(client: redis.Redis, at: datetime) -> None:
    key = scoped_key(PX_LAST_KEY, RUN_ID)
    for pt in _price_points(at):
        payload = pt.to_dict()
        payload["price_try"] = str(pt.price * Decimal("35")) if pt.quote_asset == "USDT" else None
        client.hset(key, pt.pair, json.dumps(payload))


def _persist_metrics(dsn: str) -> None:
    store = MetricStore(dsn)
    prices = {
        pt.pair: {"price": str(pt.price), "event_time": pt.event_time.isoformat(), "seq": 1,
                  "source": "test", "is_derived": False}
        for pt in _price_points(T)
    }
    for as_of, var in ((T_PREV, "100.25"), (T, "200.50")):
        store.persist_epoch(
            run_id=RUN_ID,
            as_of=as_of,
            ledger_watermark=as_of,
            max_entry_id=1,
            prices=prices,
            rows={
                "net_open_position": MetricRow(
                    kind="net_open_position", payload={"BTC": {"qty": "-10"}}
                ),
                "market_risk": MetricRow(
                    kind="market_risk",
                    payload={"historical": {"var_try": var}},
                    stale_inputs=frozenset({"FTT"}) if as_of == T else frozenset(),
                ),
            },
        )
    # Another run's rows must never leak into this run's API.
    store.persist_epoch(
        run_id="other-run", as_of=T + timedelta(hours=1), ledger_watermark=None,
        max_entry_id=0, prices=None,
        rows={"market_risk": MetricRow(kind="market_risk", payload={"x": "1"})},
    )
    # A JSONB payload carrying a raw JSON number must come back as an exact string.
    with psycopg.connect(dsn) as conn:
        conn.execute(
            """
            INSERT INTO metric_snapshots (run_id, as_of, kind, payload, payload_hash)
            VALUES (%s, %s, 'precision_probe', %s, '\\x00')
            """,
            (RUN_ID, T, Jsonb({"x": 0})),
        )
        conn.execute(
            """
            UPDATE metric_snapshots
            SET payload = '{"value": 1234.567890123456789012345}'::jsonb
            WHERE kind = 'precision_probe'
            """
        )


@pytest.fixture()
def client(seeded_db: str, redis_client: redis.Redis) -> Iterator[TestClient]:
    _write_px_last(redis_client, T)
    _persist_metrics(seeded_db)
    app = create_app(dsn=seeded_db, redis_url=API_REDIS_URL, run_id=RUN_ID)
    with TestClient(app) as tc:
        yield tc


def _no_floats(obj: object) -> None:
    assert not isinstance(obj, float), obj
    if isinstance(obj, dict):
        for v in obj.values():
            _no_floats(v)
    elif isinstance(obj, list):
        for v in obj:
            _no_floats(v)


def _get(tc: TestClient, url: str, status: int = 200) -> dict:
    resp = tc.get(url)
    assert resp.status_code == status, resp.text
    body = json.loads(resp.text, parse_float=lambda s: float(s))
    _no_floats(body)
    return body


# --------------------------------------------------------------------------------------


def test_jsonable_and_read_only_dsn() -> None:
    out = jsonable({"a": Decimal("1.10"), "b": T, "c": {1.5}, "d": (Decimal("2"),)})
    assert out == {"a": "1.10", "b": T.isoformat(), "c": ["1.5"], "d": ["2"]}
    assert "default_transaction_read_only=on" in read_only_dsn("postgresql://u:p@h:5432/db")


def test_api_sessions_are_read_only(client: TestClient) -> None:
    state = client.app.state.api
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        with state.pg() as conn:
            conn.execute(
                "INSERT INTO ledger_watermarks (stream_scope, watermark) VALUES ('x', now())"
            )


def test_health_shape(client: TestClient, redis_client: redis.Redis) -> None:
    sc = StreamClient(redis_client, run_id=RUN_ID)
    sc.ensure_group(STREAM_PRICES, CG_RISK, start_id="0")
    sc.publish(
        STREAM_PRICES,
        EventEnvelope(
            event_id="p1", event_type="price_tick", event_time=T, source="test",
            schema_version=1, seq=1, run_id=RUN_ID,
            payload={"asset": "BTC", "quote_asset": "USDT", "price": "1"},
        ),
    )
    sc.publish_dlq("validation", {"event_id": "bad-1"}, "boom")
    sc.publish_dlq("late", {"event_id": "bad-2"}, "late")
    sc.publish_dlq("late", {"event_id": "bad-3"}, "late")

    body = _get(client, "/health")
    assert body["status"] == "ok"
    assert body["run_id"] == RUN_ID
    assert body["postgres"] == {"ok": True}
    assert body["redis"] == {"ok": True}
    wm = body["ledger"]["watermark"]
    assert wm["stream_scope"] == RUN_ID
    assert wm["watermark"] == T.isoformat()
    assert wm["batch_seq"] == 3
    assert body["metrics"]["latest_as_of"] == T.isoformat()
    assert body["metrics"]["watermark_gap_seconds"] == "0.0"
    btc = body["prices"]["pairs"]["BTC/USDT"]
    assert btc["event_time"] == T.isoformat()
    assert btc["age_vs_watermark_seconds"] == "0.0"
    assert Decimal(btc["age_seconds"]) > 0
    assert body["prices"]["key"] == f"{RUN_ID}:{PX_LAST_KEY}"
    prices_stream = body["streams"]["prices"]
    assert prices_stream["length"] == 1
    assert prices_stream["groups"][CG_RISK]["lag"] == 1
    assert prices_stream["groups"][CG_RISK]["pending"] == 0
    assert body["streams"]["transfers"]["missing_groups"] == ["cg:ledger"]
    assert body["dlq"]["length"] == 3
    assert body["dlq"]["by_class"] == {"late": 2, "validation": 1}


def test_health_degraded_when_redis_down(seeded_db: str) -> None:
    app = create_app(dsn=seeded_db, redis_url="redis://localhost:1/0", run_id=RUN_ID)
    with TestClient(app) as tc:
        resp = tc.get("/health")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["redis"]["ok"] is False
    assert body["postgres"]["ok"] is True


def test_prices_latest(client: TestClient) -> None:
    body = _get(client, "/prices/latest")
    assert set(body["prices"]) == {"BTC/USDT", "ETH/USDT", "SOL/USDT", "USDC/USDT",
                                   "FTT/USDT", "USDT/TRY"}
    assert body["prices"]["BTC/USDT"]["price"] == "100000"
    assert body["prices"]["BTC/USDT"]["price_try"] == "3500000"


def test_metrics_latest(client: TestClient) -> None:
    body = _get(client, "/metrics/latest")
    assert body["kinds"] == ["market_risk", "net_open_position", "precision_probe"]
    mr = body["metrics"]["market_risk"]
    assert mr["as_of"] == T.isoformat()
    assert mr["payload"] == {"historical": {"var_try": "200.50"}}
    assert mr["stale_inputs"] == ["FTT"] and mr["stale"] is True
    assert mr["partial"] is False
    for field in ("ledger_watermark", "max_entry_id", "price_snapshot_id",
                  "price_snapshot_hash", "computed_at", "run_id", "kind"):
        assert field in mr
    assert mr["run_id"] == RUN_ID
    assert isinstance(mr["price_snapshot_id"], int)
    assert len(mr["price_snapshot_hash"]) == 64
    probe = body["metrics"]["precision_probe"]["payload"]
    assert probe == {"value": "1234.567890123456789012345"}


def test_metrics_history_as_of_and_limit(client: TestClient) -> None:
    body = _get(client, "/metrics/market_risk")
    assert [i["as_of"] for i in body["items"]] == [T.isoformat(), T_PREV.isoformat()]
    body = _get(client, "/metrics/market_risk?limit=1")
    assert len(body["items"]) == 1
    # as_of semantics: latest snapshot with as_of <= given
    q = (T - timedelta(seconds=1)).isoformat().replace("+", "%2B")
    body = _get(client, f"/metrics/market_risk?as_of={q}")
    assert body["items"][0]["as_of"] == T_PREV.isoformat()
    assert body["items"][0]["payload"]["historical"]["var_try"] == "100.25"
    early = (T_PREV - timedelta(hours=1)).isoformat().replace("+", "%2B")
    assert _get(client, f"/metrics/market_risk?as_of={early}")["items"] == []


def test_metrics_errors(client: TestClient) -> None:
    assert client.get("/metrics/does_not_exist").status_code == 404
    assert client.get("/metrics/market_risk?as_of=2022-11-06T01:00:00").status_code == 422
    assert client.get("/metrics/market_risk?as_of=garbage").status_code == 422
    assert client.get("/metrics/market_risk?limit=0").status_code == 422


def test_risk_market(client: TestClient) -> None:
    body = _get(client, "/risk/market")
    assert body["source"] == "metric_snapshots"
    assert body["net_open_position"]["payload"] == {"BTC": {"qty": "-10"}}
    assert body["market_risk"]["payload"]["historical"]["var_try"] == "200.50"


def test_risk_liquidity_on_demand(client: TestClient) -> None:
    body = _get(client, "/risk/liquidity")
    assert body["source"] == "on_demand"
    assert body["as_of"] == T.isoformat()
    payload = body["payload"]
    assert Decimal(payload["customer_liabilities_try"]) == Decimal("2043000000")
    assert Decimal(payload["lcr"]) > 0
    assert payload["band"] in ("green", "yellow", "red")
    # Sunday 04:00 Istanbul: TR banks offer no business window inside 24h
    assert payload["by_location"]["assets:tr_bank_a"]["access"]["status"] == "unreachable"
    assert payload["stale_inputs"] == [] and body["stale"] is False
    assert payload["overdue"] == [] and payload["expected_arrivals"] == []


def test_risk_liquidity_prefers_persisted_lcr(client: TestClient, seeded_db: str) -> None:
    MetricStore(seeded_db).persist_epoch(
        run_id=RUN_ID, as_of=T, ledger_watermark=T, max_entry_id=1, prices=None,
        rows={"lcr": MetricRow(kind="lcr", payload={"lcr": "3.21"})},
    )
    body = _get(client, "/risk/liquidity")
    assert body["source"] == "metric_snapshots"
    assert body["payload"] == {"lcr": "3.21"}
    assert _get(client, "/risk/liquidity?source=on_demand")["source"] == "on_demand"


def test_balance_sheet_on_demand(client: TestClient) -> None:
    body = _get(client, "/balance-sheet")
    assert body["source"] == "on_demand"
    p = body["payload"]
    assert Decimal(p["customer_liabilities_try"]) == Decimal("2043000000")
    assert Decimal(p["by_location"]["assets:cold_wallet"]) == Decimal("1022000000")
    assert Decimal(p["by_asset"]["BTC"]["price_try"]) == Decimal("3500000")
    assert body["stale"] is False
    # Historical as_of before any price -> everything non-TRY is stale/partial, not an error.
    q = SEED_TIME.isoformat().replace("+", "%2B")
    hist = _get(client, f"/balance-sheet?as_of={q}")
    assert hist["as_of"] == SEED_TIME.isoformat()
    assert hist["partial"] is True and hist["stale"] is True


def test_balance_sheet_prefers_persisted_valuation(client: TestClient, seeded_db: str) -> None:
    MetricStore(seeded_db).persist_epoch(
        run_id=RUN_ID, as_of=T, ledger_watermark=T, max_entry_id=1, prices=None,
        rows={"valuation": MetricRow(kind="valuation", payload={"total_assets_try": "1"})},
    )
    body = _get(client, "/balance-sheet")
    assert body["source"] == "metric_snapshots"
    assert body["payload"] == {"total_assets_try": "1"}
