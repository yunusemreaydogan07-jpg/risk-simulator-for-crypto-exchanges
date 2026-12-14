"""Week 8 api additions: CORS, /risk/counterparty, /risk/stress, /transfers/in-transit, /stream.

Isolation: PostgreSQL `demoborsa_risk_test_api_sse`, Redis `redis://localhost:6379/13`,
run_id `apissest`.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
import redis
from fastapi.testclient import TestClient

from api.app import create_app
from api.notes import apply_week7_migrations
from api.sse import parse_cursor, serialize_cursor
from events.envelope import EventEnvelope
from events.migrations import bootstrap_week2_accounts, ensure_test_database
from events.streams import (
    PX_LAST_KEY,
    STREAM_BREACHES,
    STREAM_DLQ,
    STREAM_LEDGER_COMMITTED,
    STREAM_METRICS,
    StreamClient,
    scoped_key,
)
from risk.store import MetricRow, MetricStore
from valuation.models import PricePoint

ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
DB_NAME = "demoborsa_risk_test_api_sse"
REDIS_URL = "redis://localhost:6379/13"
RUN_ID = "apissest"
REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_TIME = datetime(2022, 11, 6, 0, 0, tzinfo=timezone.utc)
T = SEED_TIME + timedelta(hours=1)
ORIGIN = "http://localhost:3000"

USDT_PRICES = {
    ("BTC", "USDT"): "100000",
    ("ETH", "USDT"): "3000",
    ("SOL", "USDT"): "200",
    ("USDC", "USDT"): "1",
    ("FTT", "USDT"): "20",
    ("USDT", "TRY"): "35",
}


# --------------------------------------------------------------------------------------
# Fixtures / helpers
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def dsn() -> str:
    d = ensure_test_database(ADMIN_DSN, DB_NAME)
    bootstrap_week2_accounts(d)
    apply_week7_migrations(d)
    return d


@pytest.fixture()
def r13() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(REDIS_URL)
    client.flushdb()
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


@pytest.fixture()
def seeded(dsn: str, r13: redis.Redis) -> str:
    with psycopg.connect(dsn) as conn:
        conn.execute(
            """
            TRUNCATE TABLE agent_notes, action_requests, limit_breaches, metric_snapshots,
                price_snapshots, price_ticks, ledger_watermarks, internal_transfers, postings,
                journal_entries, accounts
            RESTART IDENTITY CASCADE
            """
        )
    bootstrap_week2_accounts(dsn)
    with psycopg.connect(dsn) as conn:
        max_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM journal_entries").fetchone()[0]
        conn.execute(
            "INSERT INTO ledger_watermarks (stream_scope, batch_seq, watermark, max_entry_id) "
            "VALUES (%s, 3, %s, %s)",
            (RUN_ID, T, max_id),
        )
    key = scoped_key(PX_LAST_KEY, RUN_ID)
    for (a, q), p in USDT_PRICES.items():
        pt = PricePoint(asset=a, quote_asset=q, price=Decimal(p), event_time=T, seq=1,
                        source="test")
        r13.hset(key, pt.pair, json.dumps(pt.to_dict()))
    return dsn


@pytest.fixture()
def client(seeded: str) -> Iterator[TestClient]:
    app = create_app(dsn=seeded, redis_url=REDIS_URL, run_id=RUN_ID)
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


def _get(tc: TestClient, url: str, status: int = 200) -> dict[str, Any]:
    resp = tc.get(url)
    assert resp.status_code == status, resp.text
    body = json.loads(resp.text, parse_float=float)
    _no_floats(body)
    return body  # type: ignore[no-any-return]


def parse_sse(text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        ev: dict[str, Any] = {}
        for line in block.split("\n"):
            k, _, v = line.partition(": ")
            if k == "data":
                ev["data"] = json.loads(v)
            elif k in ("id", "event"):
                ev[k] = v
        out.append(ev)
    return out


def _env(event_id: str, event_type: str, run_id: str = RUN_ID) -> EventEnvelope:
    return EventEnvelope(
        event_id=event_id, event_type=event_type, event_time=T, source="test",
        run_id=run_id, payload={"value": "1.50", "n": 1},
    )


def _publish_all(sc: StreamClient, tag: str) -> None:
    sc.publish(STREAM_LEDGER_COMMITTED, _env(f"lc-{tag}", "ledger_committed"))
    sc.publish(STREAM_METRICS, _env(f"m-{tag}", "metrics"))
    sc.publish(STREAM_BREACHES, _env(f"b-{tag}", "breach"))
    sc.publish_dlq("validation", _env(f"d-{tag}", "trade"), "bad", source_stream="trades")


def _live(app_client: TestClient, r: redis.Redis, publish: Any, delay: float = 1.0,
          **params: Any) -> list[dict[str, Any]]:
    """Open /stream; publish `publish()` from a thread after `delay` seconds."""
    t = threading.Timer(delay, publish)
    t.start()
    try:
        resp = app_client.get("/stream", params=params)
    finally:
        t.join()
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/event-stream")
    return parse_sse(resp.text)


# --------------------------------------------------------------------------------------
# CORS
# --------------------------------------------------------------------------------------


def test_cors(client: TestClient) -> None:
    pre = client.options("/limits", headers={
        "Origin": ORIGIN, "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "content-type",
    })
    assert pre.status_code == 200
    assert pre.headers["access-control-allow-origin"] == ORIGIN
    resp = client.get("/health", headers={"Origin": ORIGIN})
    assert resp.headers["access-control-allow-origin"] == ORIGIN
    other = client.get("/health", headers={"Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in other.headers


def test_cors_env_and_wildcard(seeded: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORS_ORIGINS", " https://a.example, ,https://b.example")
    with TestClient(create_app(dsn=seeded, redis_url=REDIS_URL, run_id=RUN_ID)) as tc:
        assert tc.get("/health", headers={"Origin": "https://b.example"}).headers[
            "access-control-allow-origin"] == "https://b.example"
        assert "access-control-allow-origin" not in tc.get(
            "/health", headers={"Origin": ORIGIN}).headers
    monkeypatch.setenv("CORS_ORIGINS", "https://a.example,*")
    with TestClient(create_app(dsn=seeded, redis_url=REDIS_URL, run_id=RUN_ID)) as tc:
        assert tc.get("/health", headers={"Origin": "https://z.example"}).headers[
            "access-control-allow-origin"] == "*"
    with TestClient(create_app(dsn=seeded, redis_url=REDIS_URL, run_id=RUN_ID,
                               cors_origins=["https://c.example"])) as tc:
        assert tc.get("/health", headers={"Origin": "https://c.example"}).headers[
            "access-control-allow-origin"] == "https://c.example"


# --------------------------------------------------------------------------------------
# /risk/counterparty, /risk/stress
# --------------------------------------------------------------------------------------


def test_counterparty_on_demand_and_persisted(client: TestClient, seeded: str) -> None:
    body = _get(client, "/risk/counterparty")
    assert body["source"] == "on_demand" and body["kind"] == "counterparty"
    assert body["as_of"] == T.isoformat() and body["stale"] is False
    p = body["payload"]
    assert p["max_exposure_counterparty"] == "assets:offshore_ftx" or \
        p["max_exposure_counterparty"] == "offshore_ftx"
    ratio = Decimal(p["max_exposure_to_equity"])
    assert Decimal("2.4") < ratio < Decimal("2.6"), ratio  # FTX ~2.48x equity

    MetricStore(seeded).persist_epoch(
        run_id=RUN_ID, as_of=T, ledger_watermark=T, max_entry_id=1, prices=None,
        rows={"counterparty": MetricRow(kind="counterparty",
                                        payload={"max_exposure_to_equity": "2.48"})},
    )
    persisted = _get(client, "/risk/counterparty")
    assert persisted["source"] == "metric_snapshots"
    assert persisted["payload"] == {"max_exposure_to_equity": "2.48"}
    forced = _get(client, "/risk/counterparty?source=on_demand")
    assert forced["source"] == "on_demand"
    assert client.get("/risk/counterparty?source=bogus").status_code == 422
    assert client.get("/risk/counterparty?as_of=garbage").status_code == 422


def test_stress_on_demand_and_persisted(client: TestClient, seeded: str) -> None:
    body = _get(client, "/risk/stress")
    assert body["source"] == "on_demand" and body["kind"] == "stress"
    p = body["payload"]
    assert len(p["scenarios"]) >= 1
    assert p["worst_scenario"] is not None
    Decimal(p["worst_loss_to_equity"])  # a decimal string, not a float
    assert p["worst_scenario"] in p["scenarios"]  # scenarios keyed by name

    MetricStore(seeded).persist_epoch(
        run_id=RUN_ID, as_of=T, ledger_watermark=T, max_entry_id=1, prices=None,
        rows={"stress": MetricRow(kind="stress", payload={"worst_loss_to_equity": "1.4"})},
    )
    persisted = _get(client, "/risk/stress")
    assert persisted["source"] == "metric_snapshots"
    assert persisted["payload"]["worst_loss_to_equity"] == "1.4"
    assert _get(client, "/risk/stress?source=on_demand")["source"] == "on_demand"


# --------------------------------------------------------------------------------------
# /transfers/in-transit
# --------------------------------------------------------------------------------------


def _insert_transfer(dsn: str, cid: str, src: str, counterparty: str | None,
                     expected_by: datetime) -> None:
    with psycopg.connect(dsn) as conn:
        entry_id = conn.execute("SELECT MIN(id) FROM journal_entries").fetchone()[0]
        conn.execute(
            """
            INSERT INTO internal_transfers (correlation_id, source_account_code,
                dest_account_code, in_transit_account_code, counterparty_ref, asset, amount,
                status, initiated_at, expected_by, initiated_entry_id)
            VALUES (%s, %s, 'assets:hot_wallet', 'assets:in_transit:offshore_ftx', %s, 'BTC',
                    2, 'INITIATED', %s, %s, %s)
            """,
            (cid, src, counterparty, T - timedelta(hours=3), expected_by, entry_id),
        )


def test_transfers_in_transit(client: TestClient, seeded: str) -> None:
    empty = _get(client, "/transfers/in-transit")
    assert empty["open_count"] == 0 and empty["items"] == []
    assert empty["frozen_counterparties"] == []

    _insert_transfer(seeded, "tr-overdue", "assets:offshore_ftx", "assets:offshore_ftx",
                     T - timedelta(hours=1))
    _insert_transfer(seeded, "tr-ok", "assets:cold_wallet", None, T + timedelta(hours=2))
    body = _get(client, "/transfers/in-transit")
    assert body["open_count"] == 2 and body["overdue_count"] == 1
    assert body["frozen_counterparties"] == ["assets:offshore_ftx"]
    items = {i["transfer_id"]: i for i in body["items"]}
    assert items["tr-overdue"]["status"] == "OVERDUE"
    assert items["tr-overdue"]["overdue_seconds"] == 3600
    assert items["tr-overdue"]["from_account"] == "assets:offshore_ftx"
    assert items["tr-ok"]["status"] == "IN_TRANSIT" and items["tr-ok"]["overdue_seconds"] == 0
    # 2 BTC * 100000 USDT * 35 TRY
    assert Decimal(items["tr-overdue"]["value_try"]) == Decimal("7000000")
    assert isinstance(items["tr-ok"]["value_try"], str)
    assert Decimal(body["total_in_transit_try"]) == Decimal("14000000")
    assert Decimal(body["total_overdue_try"]) == Decimal("7000000")

    # read-only session: no writes possible through the api's connection
    state = client.app.state.api
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        with state.pg() as conn:
            conn.execute("DELETE FROM internal_transfers")


# --------------------------------------------------------------------------------------
# /stream
# --------------------------------------------------------------------------------------


def test_cursor_helpers() -> None:
    assert parse_cursor(None) == {n: "0-0" for n in parse_cursor("")}
    c = parse_cursor("metrics=17-1;bogus=5-5;breaches=zzz;dlq=3")
    assert c["metrics"] == "17-1" and c["breaches"] == "0-0" and c["dlq"] == "3-0"
    assert serialize_cursor(c).startswith("ledger_committed=0-0;metrics=17-1;")


def test_stream_initial_snapshot_and_live_events(
    client: TestClient, r13: redis.Redis
) -> None:
    sc = StreamClient(redis_client=r13, run_id=RUN_ID)
    # pre-existing entries must NOT be replayed on a fresh connection
    _publish_all(sc, "old")
    events = _live(client, r13, lambda: _publish_all(sc, "new"),
                   max_events=5, timeout_seconds=10)
    assert [e["event"] for e in events] == [
        "snapshot", "ledger_committed", "metrics", "breaches", "dlq"]
    snap = events[0]["data"]
    assert snap["reason"] == "initial" and snap["run_id"] == RUN_ID
    assert {"total", "green", "yellow", "red", "pending_actions"} == set(
        snap["limits_summary"])
    assert events[1]["data"]["event_id"] == "lc-new"
    assert events[1]["data"]["payload"] == {"value": "1.50", "n": 1}
    assert events[4]["data"]["payload"]["dlq_class"] == "validation"
    ids = [e["id"] for e in events]
    assert len(set(ids)) == 5
    last = parse_cursor(ids[-1])
    for name in ("ledger_committed", "metrics", "breaches", "dlq"):
        assert last[name] != "0-0"
    # group-free: the bridge never creates consumer groups
    for name in ("ledger_committed", "metrics", "breaches", "dlq"):
        assert r13.xinfo_groups(f"{RUN_ID}:{name}") == []


def test_stream_resume_with_last_event_id(client: TestClient, r13: redis.Redis) -> None:
    sc = StreamClient(redis_client=r13, run_id=RUN_ID)
    first = _live(client, r13, lambda: _publish_all(sc, "a"), max_events=3, timeout_seconds=10)
    assert [e["event"] for e in first] == ["snapshot", "ledger_committed", "metrics"]
    resume_id = first[1]["id"]  # after ledger_committed only
    sc.publish(STREAM_BREACHES, _env("b-extra", "breach"))
    resp = client.get("/stream", params={"max_events": 3, "timeout_seconds": 5},
                      headers={"Last-Event-ID": resume_id})
    got = parse_sse(resp.text)
    assert [e["event"] for e in got][0] != "snapshot"
    kinds = [(e["event"], e["data"]["event_id"]) for e in got]
    # replays everything after the cursor exactly once, no snapshot, no duplicates
    assert kinds == [("metrics", "m-a"), ("breaches", "b-a"), ("breaches", "b-extra")]


def test_stream_resume_no_duplicates(client: TestClient, r13: redis.Redis) -> None:
    sc = StreamClient(redis_client=r13, run_id=RUN_ID)
    _publish_all(sc, "x")
    cursor = serialize_cursor({
        n: r13.xrevrange(f"{RUN_ID}:{n}", count=1)[0][0].decode()
        for n in ("ledger_committed", "metrics", "breaches", "dlq")
    })
    sc.publish(STREAM_METRICS, _env("m-new", "metrics"))
    got = parse_sse(client.get(
        "/stream", params={"max_events": 1, "timeout_seconds": 5},
        headers={"Last-Event-ID": cursor}).text)
    assert [(e["event"], e["data"]["event_id"]) for e in got] == [("metrics", "m-new")]


def test_stream_trimmed_fallback(client: TestClient, r13: redis.Redis) -> None:
    sc = StreamClient(redis_client=r13, run_id=RUN_ID)
    ids = []
    for i in range(4):
        ids.append(sc.publish(STREAM_METRICS, _env(f"m-{i}", "metrics")))
        time.sleep(0.003)
    old_cursor = serialize_cursor({"metrics": ids[0]})
    r13.xtrim(f"{RUN_ID}:metrics", minid=ids[3], approximate=False)  # ids[0..2] evicted
    got = parse_sse(client.get(
        "/stream", params={"max_events": 1, "timeout_seconds": 5},
        headers={"Last-Event-ID": old_cursor}).text)
    assert got[0]["event"] == "snapshot"
    snap = got[0]["data"]
    assert snap["reason"] == "trimmed_fallback"
    assert "limits_summary" in snap and "as_of" in snap
    assert parse_cursor(got[0]["id"])["metrics"] == ids[3]


def test_stream_heartbeat(client: TestClient) -> None:
    got = parse_sse(client.get(
        "/stream", params={"timeout_seconds": 1.5, "keepalive_seconds": 0.3}).text)
    kinds = [e["event"] for e in got]
    assert kinds[0] == "snapshot" and "heartbeat" in kinds
    hb = next(e for e in got if e["event"] == "heartbeat")["data"]
    assert hb["run_id"] == RUN_ID and "ts" in hb
