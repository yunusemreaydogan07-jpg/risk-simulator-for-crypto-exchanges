"""Agent tool endpoints and agent_notes API (Hafta 7; FR-7.1/7.2, NFR-8, NFR-9, ADR-0007).

Scenario: three epochs (T0 GREEN, T0+1h stress RED with pending actions, T0+2h back to
GREEN — actions EXPIRED, FTT crashes further). Tools queried with ``as_of = T0+1h`` must
not see anything from T0+2h (no look-ahead).

Isolation: PostgreSQL `demoborsa_risk_test_api_agent`, Redis `redis://localhost:6379/9`.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import psycopg
import pytest
import redis
from fastapi.testclient import TestClient

from api.app import create_app
from api.notes import apply_week7_migrations
from events.envelope import EventEnvelope
from events.migrations import ensure_test_database
from events.streams import STREAM_METRICS, StreamClient
from limits.engine import LimitEngine
from risk.store import MetricRow, MetricStore

ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
DB_NAME = "demoborsa_risk_test_api_agent"
REDIS_URL = "redis://localhost:6379/9"
RUN_ID = "apiagent"
T0 = datetime(2022, 11, 8, 12, 0, tzinfo=timezone.utc)
T1 = T0 + timedelta(hours=1)
T2 = T0 + timedelta(hours=2)
STRESS_LIMIT = "stress.worst_loss_to_equity"

NEWS = [
    {"id": "n1", "published_at": "2022-11-08T09:00:00+00:00", "title": "FTX bilanço sızıntısı",
     "summary": "Alameda varlıklarının büyük kısmı FTT.", "source": "test", "tags": ["ftx"],
     "assets": ["FTT"], "counterparties": ["offshore_ftx"]},
    {"id": "n2", "published_at": "2022-11-08T12:30:00+00:00", "title": "FTX çekimleri durdurdu",
     "summary": "Çekimler durdu.", "source": "test", "tags": ["ftx"], "assets": ["FTT"],
     "counterparties": ["offshore_ftx"]},
    {"id": "n3", "published_at": "2022-11-08T14:00:00+00:00", "title": "GELECEK HABER",
     "summary": "look-ahead", "source": "test", "tags": [], "assets": [], "counterparties": []},
]


def fake_news(as_of: datetime, window: timedelta) -> list[dict[str, Any]]:
    """Deliberately ignores as_of: the api must filter future items itself."""
    return list(NEWS)


# --------------------------------------------------------------------------------------
# Scenario helpers (reused by tests/test_agent.py)
# --------------------------------------------------------------------------------------


def metrics_payload(as_of: datetime, *, worst: str, ftt_price: str,
                    stale_inputs: list[str] | None = None) -> dict[str, Any]:
    stale = list(stale_inputs or [])
    metrics: dict[str, Any] = {
        "valuation": {
            "total_assets_try": "2120000000", "customer_liabilities_try": "2042250000",
            "house_equity_try": "77750000",
            "by_location": {"hot_wallet": "378000000", "offshore_ftx": "192500000"},
            "by_asset": {
                "FTT": {"price_try": ftt_price, "assets_try": "5000000",
                        "liabilities_try": "0", "house_equity_try": "5000000",
                        "net_open_position_qty": "10000", "net_open_position_try": "5000000",
                        "stale": bool(stale)},
                "BTC": {"price_try": "300000", "assets_try": "900000000",
                        "liabilities_try": "900000000", "house_equity_try": "0",
                        "net_open_position_qty": "0", "net_open_position_try": "0",
                        "stale": False},
            },
            "stale_inputs": stale, "partial": False,
        },
        "lcr": {"lcr": "2.0", "stale_inputs": []},
        "counterparty": {
            "max_exposure_try": "192500000", "house_equity_try": "77750000",
            "total_assets_try": "2120000000", "max_share_of_total_assets": "0.0908",
            "max_exposure_to_equity": "2.4759", "hhi": "0.187",
            "max_exposure_counterparty": "offshore_ftx", "stale_inputs": [],
            "counterparties": {
                "offshore_ftx": {"category": "exchange", "exposure_try": "192500000",
                                 "in_transit_try": "0", "exposure_to_equity": "2.4759",
                                 "share_of_total_assets": "0.0908", "stale": False},
                "bank_a": {"category": "bank", "exposure_try": "50000000",
                           "in_transit_try": "0", "exposure_to_equity": "0.6431",
                           "share_of_total_assets": "0.0236", "stale": False},
            },
        },
        "stress": {"worst_loss_to_equity": worst, "worst_scenario": "ftx_default",
                   "worst_loss_try": str(Decimal(worst) * Decimal("77750000")),
                   "stale_inputs": []},
    }
    return {
        "as_of": as_of.isoformat(), "ledger_watermark": as_of.isoformat(), "max_entry_id": 3,
        "price_snapshot_id": None, "stale": bool(stale), "stale_inputs": stale,
        "metrics": metrics,
    }


def publish_epoch(dsn: str, sc: StreamClient, as_of: datetime, run_id: str, **kw: Any) -> None:
    payload = metrics_payload(as_of, **kw)
    MetricStore(dsn).persist_epoch(
        run_id=run_id, as_of=as_of, ledger_watermark=as_of, max_entry_id=3, prices=None,
        rows={k: MetricRow(kind=k, payload=v, stale_inputs=frozenset(v.get("stale_inputs", [])))
              for k, v in payload["metrics"].items()},
    )
    sc.publish(STREAM_METRICS, EventEnvelope(
        event_id=f"metrics:{run_id}:{as_of.isoformat()}", event_type="metrics",
        event_time=as_of, source="risk-engine", run_id=run_id, payload=payload))


def build_scenario(dsn: str, sc: StreamClient, eng: LimitEngine, run_id: str,
                   *, recover: bool = True) -> None:
    """T0 GREEN, T1 stress RED (+ pending actions), T2 GREEN (actions EXPIRED)."""
    publish_epoch(dsn, sc, T0, run_id, worst="0.2", ftt_price="450")
    publish_epoch(dsn, sc, T1, run_id, worst="1.4", ftt_price="300")
    eng.process_once()
    if recover:
        publish_epoch(dsn, sc, T2, run_id, worst="0.2", ftt_price="100")
        eng.process_once()


def clean_db(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "TRUNCATE TABLE agent_notes, action_requests, limit_breaches, metric_snapshots, "
            "price_snapshots RESTART IDENTITY CASCADE"
        )


# --------------------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def dsn() -> str:
    d = ensure_test_database(ADMIN_DSN, DB_NAME)
    apply_week7_migrations(d)
    apply_week7_migrations(d)  # idempotent
    return d


@pytest.fixture()
def r9() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(REDIS_URL)
    client.flushdb()
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


@pytest.fixture()
def world(dsn: str, r9: redis.Redis) -> Iterator[TestClient]:
    clean_db(dsn)
    sc = StreamClient(redis_client=r9, run_id=RUN_ID)
    eng = LimitEngine(stream_client=sc, dsn=dsn, consumer_name="le-agent-api")
    eng.initialize()
    build_scenario(dsn, sc, eng, RUN_ID)
    app = create_app(dsn=dsn, redis_url=REDIS_URL, run_id=RUN_ID, news_loader=fake_news,
                     internal_token="")
    with TestClient(app) as client:
        yield client


def _red_breach(client: TestClient) -> dict[str, Any]:
    items = client.get("/breaches", params={"limit_id": STRESS_LIMIT}).json()["items"]
    return next(b for b in items if b["new_state"] == "RED")


# --------------------------------------------------------------------------------------
# Tool endpoints
# --------------------------------------------------------------------------------------


def test_exposure_shape_and_no_look_ahead(world: TestClient) -> None:
    body = world.get("/agent/tools/exposure", params={"as_of": T1.isoformat()}).json()
    assert body["tool"] == "get_exposure"
    assert body["as_of"] == T1.isoformat()
    assert body["stale"] is False and body["stale_inputs"] == []
    secs = body["sections"]
    assert set(secs) >= {"balance_sheet", "counterparty", "liquidity", "stress"}
    for sec in secs.values():
        assert {"as_of", "stale", "stale_inputs", "lag_seconds"} <= set(sec)
    assert secs["stress"]["worst_loss_to_equity"] == "1.4"        # T1, not T2's 0.2
    assert secs["stress"]["as_of"] == T1.isoformat()
    bs = secs["balance_sheet"]
    assert bs["house_equity_try"] == "77750000"
    assert bs["equity_to_total_assets"] == "0.036675"
    assert bs["by_asset"]["FTT"]["price_try"] == "300"
    cp = secs["counterparty"]
    assert cp["max_exposure_counterparty"] == "offshore_ftx"
    assert [c["counterparty"] for c in cp["top_counterparties"]] == ["offshore_ftx", "bank_a"]
    # between epochs: last metric at or before as_of, lag reported
    mid = world.get("/agent/tools/exposure",
                    params={"as_of": (T1 + timedelta(minutes=30)).isoformat()}).json()
    assert mid["sections"]["stress"]["worst_loss_to_equity"] == "1.4"
    assert mid["sections"]["stress"]["lag_seconds"] == "1800.0"
    # latest without as_of sees T2
    latest = world.get("/agent/tools/exposure").json()
    assert latest["sections"]["stress"]["worst_loss_to_equity"] == "0.2"


def test_exposure_stale_flag(dsn: str, world: TestClient, r9: redis.Redis) -> None:
    sc = StreamClient(redis_client=r9, run_id=RUN_ID)
    t3 = T2 + timedelta(hours=1)
    publish_epoch(dsn, sc, t3, RUN_ID, worst="0.2", ftt_price="90", stale_inputs=["FTT/TRY"])
    body = world.get("/agent/tools/exposure", params={"as_of": t3.isoformat()}).json()
    assert body["stale"] is True and body["stale_inputs"] == ["FTT/TRY"]
    assert body["sections"]["balance_sheet"]["stale"] is True


def test_limit_breach_masks_later_action_status(world: TestClient) -> None:
    red = _red_breach(world)
    # today the actions are EXPIRED (limit recovered at T2) ...
    assert {a["status"] for a in red["actions"]} >= {"EXPIRED"}
    body = world.get("/agent/tools/limit_breach",
                     params={"breach_id": red["breach_id"], "as_of": T1.isoformat()}).json()
    assert body["tool"] == "get_limit_breach" and body["as_of"] == T1.isoformat()
    assert "stale" in body and "stale_inputs" in body
    b = body["breach"]
    assert b["new_state"] == "RED" and b["value"] == "1.4" and b["threshold"] == "1.0"
    # ... but at T1 they were pending: no look-ahead into the later status
    statuses = {a["action_type"]: a["status"] for a in b["actions"]}
    assert statuses["stop_new_transfers"] == "PENDING_APPROVAL"
    assert statuses["alert"] == "NOTIFIED"
    assert body["threshold_gap"] == {"value_minus_threshold": "0.4",
                                     "value_to_threshold": "1.400000"}
    assert body["limit"]["thresholds"] == {"yellow": "0.5", "red": "1.0"}
    assert body["limit"]["owner"]

    by_limit = world.get("/agent/tools/limit_breach",
                         params={"limit_id": STRESS_LIMIT, "as_of": T1.isoformat()}).json()
    assert by_limit["breach"]["breach_id"] == red["breach_id"]
    latest = world.get("/agent/tools/limit_breach", params={"limit_id": STRESS_LIMIT}).json()
    assert latest["breach"]["new_state"] == "GREEN"
    assert latest["previous_transitions"][0]["breach_id"] == red["breach_id"]


def test_limit_breach_future_breach_is_404(world: TestClient) -> None:
    items = world.get("/breaches", params={"limit_id": STRESS_LIMIT}).json()["items"]
    green = next(b for b in items if b["new_state"] == "GREEN")
    r = world.get("/agent/tools/limit_breach",
                  params={"breach_id": green["breach_id"], "as_of": T1.isoformat()})
    assert r.status_code == 404
    assert world.get("/agent/tools/limit_breach").status_code == 422
    assert world.get("/agent/tools/limit_breach",
                     params={"limit_id": STRESS_LIMIT,
                             "as_of": (T0 - timedelta(days=1)).isoformat()}).status_code == 404


def test_price_history_capped_at_as_of(world: TestClient) -> None:
    body = world.get("/agent/tools/price_history", params={
        "asset": "ftt", "start": (T0 - timedelta(hours=1)).isoformat(),
        "end": (T2 + timedelta(hours=5)).isoformat(), "as_of": T1.isoformat(),
        "interval": "raw",
    }).json()
    assert body["tool"] == "get_price_history" and body["asset"] == "FTT"
    assert body["as_of"] == T1.isoformat() and body["end"] == T1.isoformat()
    assert [p["price"] for p in body["points"]] == ["450", "300"]       # no T2 (100)
    s = body["summary"]
    assert s["first"] == "450" and s["last"] == "300"
    assert s["change_pct"] == "-33.33" and s["drawdown_from_max_pct"] == "-33.33"
    assert body["stale"] is False and body["quote_asset"] == "TRY"
    hourly = world.get("/agent/tools/price_history", params={
        "asset": "FTT", "start": T0.isoformat(), "end": T2.isoformat(), "interval": "4h",
    }).json()
    assert len(hourly["points"]) == 1 and hourly["points"][0]["price"] == "100"
    assert world.get("/agent/tools/price_history",
                     params={"asset": "FTT", "interval": "7m"}).status_code == 422
    empty = world.get("/agent/tools/price_history", params={"asset": "NOPE",
                                                            "as_of": T1.isoformat()}).json()
    assert empty["points"] == [] and empty["stale"] is True and empty["summary"] is None


def test_news_filters_future_items(world: TestClient) -> None:
    body = world.get("/agent/tools/news",
                     params={"as_of": "2022-11-08T13:00:00+00:00", "window_hours": 24}).json()
    assert body["tool"] == "get_news" and body["source_available"] is True
    assert body["stale"] is False
    assert [n["id"] for n in body["items"]] == ["n2", "n1"]      # n3 is after as_of
    narrow = world.get("/agent/tools/news",
                       params={"as_of": "2022-11-08T13:00:00+00:00", "window_hours": 2}).json()
    assert [n["id"] for n in narrow["items"]] == ["n2"]
    assert set(body["items"][0]) >= {"id", "published_at", "title", "summary", "source",
                                     "tags", "assets", "counterparties"}


def test_tool_endpoints_are_get_only(world: TestClient) -> None:
    for path in ("/agent/tools/exposure", "/agent/tools/limit_breach",
                 "/agent/tools/price_history", "/agent/tools/news"):
        assert world.post(path, json={}).status_code == 405


# --------------------------------------------------------------------------------------
# Notes
# --------------------------------------------------------------------------------------


def _note_body(breach_id: int, **kw: Any) -> dict[str, Any]:
    body = {
        "kind": "breach_note", "breach_id": breach_id, "model": "fake-model",
        "note_markdown": "## not\n", "structured": {"neden": "x", "etki": "y", "oneri": []},
        "tool_calls": [{"name": "get_exposure", "output": {"a": "1"}}],
        "verification": {"passed": True, "checked_numbers": [], "unmatched": []},
        "attempts": 1,
        # caller-supplied audit refs are ignored for breach notes (taken from the breach row)
        "as_of": "2030-01-01T00:00:00+00:00", "limit_id": "bogus",
    }
    body.update(kw)
    return body


def test_internal_notes_idempotent_and_audited(world: TestClient) -> None:
    red = _red_breach(world)
    r1 = world.post("/internal/notes", json=_note_body(red["breach_id"]))
    assert r1.status_code == 201 and r1.json()["created"] is True
    note = r1.json()["note"]
    assert note["as_of"] == T1.isoformat() and note["limit_id"] == STRESS_LIMIT
    assert note["ledger_watermark"] == red["ledger_watermark"]
    assert note["subject_key"] == f"breach:{red['breach_id']}"
    assert note["verification_passed"] is True

    r2 = world.post("/internal/notes", json=_note_body(red["breach_id"], model="other"))
    assert r2.status_code == 200 and r2.json()["created"] is False
    assert r2.json()["note"]["note_id"] == note["note_id"]
    assert r2.json()["note"]["model"] == "fake-model"

    listing = world.get("/notes", params={"kind": "breach_note"}).json()
    assert [n["note_id"] for n in listing["items"]] == [note["note_id"]]
    assert "tool_calls" not in listing["items"][0]
    assert world.get("/notes", params={"breach_id": red["breach_id"]}).json()["items"]
    assert world.get("/notes", params={"verified": False}).json()["items"] == []
    detail = world.get(f"/notes/{note['note_id']}").json()
    assert detail["tool_calls"][0]["name"] == "get_exposure"
    assert detail["structured"]["neden"] == "x"
    assert world.get("/notes/999999").status_code == 404
    assert world.get("/notes", params={"kind": "nope"}).status_code == 422


def test_internal_notes_validation(world: TestClient) -> None:
    assert world.post("/internal/notes", json=_note_body(999999)).status_code == 404
    assert world.post("/internal/notes", json=_note_body(1, kind="x")).status_code == 422
    nb = {**_note_body(1), "breach_id": None}
    assert world.post("/internal/notes", json=nb).status_code == 422
    # board report: as_of required; subject_key gives idempotency
    br = {"kind": "board_report", "model": "m", "note_markdown": "# rapor",
          "verification": {"passed": False, "unmatched": ["5"]}}
    assert world.post("/internal/notes", json=br).status_code == 422
    br["as_of"] = T2.isoformat()
    br["subject_key"] = "week:2022-W45"
    r = world.post("/internal/notes", json=br)
    assert r.status_code == 201 and r.json()["note"]["verification_passed"] is False
    assert world.post("/internal/notes", json=br).json()["created"] is False


def test_internal_notes_token(dsn: str, world: TestClient) -> None:
    app = create_app(dsn=dsn, redis_url=REDIS_URL, run_id=RUN_ID, internal_token="s3cret")
    red = _red_breach(world)
    with TestClient(app) as c:
        assert c.post("/internal/notes", json=_note_body(red["breach_id"])).status_code == 403
        ok = c.post("/internal/notes", json=_note_body(red["breach_id"]),
                    headers={"X-Internal-Token": "s3cret"})
        assert ok.status_code == 201


def test_agent_notes_rejects_direct_inconsistent_rows(dsn: str, world: TestClient) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        with psycopg.connect(dsn) as conn:
            conn.execute(
                "INSERT INTO agent_notes (run_id, kind, subject_key, as_of, model, "
                "note_markdown, verification, verification_passed) VALUES "
                "('x', 'breach_note', 'k', now(), 'm', 'n', '{}', false)"
            )
