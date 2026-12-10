"""API for limits, breaches and the human approval path (Hafta 5; FR-6.4, NFR-9, ADR-0004).

End-to-end: metrics -> limit-engine -> RED_PENDING_APPROVAL -> POST decision -> approvals
-> limit-engine -> MITIGATED.

Isolation: PostgreSQL `demoborsa_risk_test_api_limits`, Redis `redis://localhost:6379/12`
with run_id-scoped keys.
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
from events.envelope import EventEnvelope
from events.migrations import ensure_test_database
from events.streams import CG_LIMITS, STREAM_APPROVALS, STREAM_METRICS, StreamClient
from limits.engine import LimitEngine
from limits.store import apply_week5_migrations
from risk.store import MetricRow, MetricStore

ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
DB_NAME = "demoborsa_risk_test_api_limits"
REDIS_URL = "redis://localhost:6379/12"
RUN_ID = "apilim"
T0 = datetime(2022, 11, 8, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def dsn() -> str:
    d = ensure_test_database(ADMIN_DSN, DB_NAME)
    apply_week5_migrations(d)
    return d


@pytest.fixture()
def clean(dsn: str) -> str:
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "TRUNCATE TABLE action_requests, limit_breaches, metric_snapshots, price_snapshots "
            "RESTART IDENTITY CASCADE"
        )
    return dsn


@pytest.fixture()
def r12() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(REDIS_URL)
    client.flushdb()
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


@pytest.fixture()
def setup(clean: str, r12: redis.Redis) -> Iterator[tuple[TestClient, LimitEngine, StreamClient]]:
    sc = StreamClient(redis_client=r12, run_id=RUN_ID)
    eng = LimitEngine(stream_client=sc, dsn=clean, consumer_name="le-api")
    eng.initialize()
    app = create_app(dsn=clean, redis_url=REDIS_URL, run_id=RUN_ID)
    with TestClient(app) as client:
        yield client, eng, sc


def _metrics(as_of: datetime, *, worst: str | None, lcr: str = "2.0") -> dict[str, Any]:
    metrics: dict[str, Any] = {
        "valuation": {"house_equity_try": "77750000", "stale_inputs": []},
        "lcr": {"lcr": lcr, "stale_inputs": []},
        "counterparty": {
            "max_exposure_try": "192500000", "house_equity_try": "77750000",
            "max_share_of_total_assets": "0.0908", "hhi": "0.187",
            "max_exposure_counterparty": "assets:offshore_ftx", "stale_inputs": [],
        },
    }
    if worst is not None:
        metrics["stress"] = {"worst_loss_to_equity": worst, "stale_inputs": []}
    return {
        "as_of": as_of.isoformat(), "ledger_watermark": as_of.isoformat(), "max_entry_id": 3,
        "price_snapshot_id": None, "stale": False, "stale_inputs": [], "metrics": metrics,
    }


def _publish(sc: StreamClient, as_of: datetime, **kw: Any) -> dict[str, Any]:
    payload = _metrics(as_of, **kw)
    sc.publish(STREAM_METRICS, EventEnvelope(
        event_id=f"metrics:{RUN_ID}:{as_of.isoformat()}", event_type="metrics",
        event_time=as_of, source="risk-engine", run_id=RUN_ID, payload=payload))
    return payload


def _persist_snapshots(dsn: str, payload: dict[str, Any]) -> None:
    MetricStore(dsn).persist_epoch(
        run_id=RUN_ID, as_of=datetime.fromisoformat(payload["as_of"]), ledger_watermark=None,
        max_entry_id=3, prices=None,
        rows={k: MetricRow(kind=k, payload=v) for k, v in payload["metrics"].items()},
    )


def _limit(body: dict[str, Any], lid: str) -> dict[str, Any]:
    return next(x for x in body["limits"] if x["id"] == lid)


def test_end_to_end_approval_flow(setup: tuple[TestClient, LimitEngine, StreamClient],
                                  clean: str, r12: redis.Redis) -> None:
    client, eng, sc = setup
    # before anything: every configured limit GREEN, nothing evaluated
    body = client.get("/limits").json()
    assert {x["status"] for x in body["limits"]} == {"GREEN"}
    assert all(x["evaluated"] is False for x in body["limits"])

    p0 = _publish(sc, T0, worst="0.2")
    p1 = _publish(sc, T0 + timedelta(hours=1), worst="1.4")   # stress loss > equity -> RED
    _persist_snapshots(clean, p0)
    _persist_snapshots(clean, p1)
    eng.process_once()

    body = client.get("/limits").json()
    stress = _limit(body, "stress.worst_loss_to_equity")
    assert stress["colour"] == "RED" and stress["status"] == "RED_PENDING_APPROVAL"
    assert stress["owner"] == "Risk Direktörü (CRO)"
    assert stress["current"]["value"] == "1.4"
    assert stress["last_breach"]["previous_state"] == "GREEN"
    assert {a["action_type"] for a in stress["pending_actions"]} == {
        "stop_new_transfers", "hedge_suggestion"
    }
    cp = _limit(body, "counterparty.max_exposure_to_equity")
    assert cp["status"] == "GREEN"
    assert Decimal(cp["current"]["value"]).quantize(Decimal("0.01")) == Decimal("2.48")
    assert cp["thresholds"] == {"yellow": "3.0", "red": "5.0"}

    breaches = client.get("/breaches").json()["items"]
    assert [b["limit_id"] for b in breaches] == ["stress.worst_loss_to_equity"]
    assert breaches[0]["value"] == "1.4" and breaches[0]["threshold"] == "1.0"
    assert client.get("/breaches", params={"as_of": T0.isoformat()}).json()["items"] == []

    pending = client.get("/actions", params={"status": "PENDING_APPROVAL"}).json()["items"]
    stop = next(a for a in pending if a["action_type"] == "stop_new_transfers")
    assert stop["target"] == "assets:offshore_ftx"
    assert client.get("/actions", params={"status": "bogus"}).status_code == 422

    # reason is mandatory, decision must be approve|reject
    url = f"/actions/{stop['action_request_id']}/decision"
    assert client.post(url, json={"decision": "approve", "decided_by": "cro", "reason": " "}
                       ).status_code == 422
    assert client.post(url, json={"decision": "approve", "decided_by": "cro"}).status_code == 422
    assert client.post(url, json={"decision": "maybe", "decided_by": "cro", "reason": "x"}
                       ).status_code == 422
    assert client.post("/actions/999999/decision",
                       json={"decision": "approve", "decided_by": "cro", "reason": "x"}
                       ).status_code == 404

    resp = client.post(url, json={"decision": "approve", "decided_by": "ayse.cro",
                                  "reason": "FTX çekimleri gecikti; yeni transfer yok"})
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["published"] is True
    assert out["action"]["decision"] == "approve"
    assert out["action"]["status"] == "PENDING_APPROVAL"  # status is limit-engine's field
    assert out["action"]["decision_as_of"] == (T0 + timedelta(hours=1)).isoformat()

    # double decision -> 409
    again = client.post(url, json={"decision": "reject", "decided_by": "x", "reason": "y"})
    assert again.status_code == 409
    assert "already decided" in again.json()["detail"]["error"]

    # approvals stream carries the decision; limit-engine advances the state
    msgs = r12.xrange(sc.stream_key(STREAM_APPROVALS))
    assert len(msgs) == 1
    env = EventEnvelope.from_redis_fields(msgs[0][1])
    assert env.payload["action_request_id"] == stop["action_request_id"]
    assert env.payload["decided_by"] == "ayse.cro"
    res = eng.process_once()
    assert [a.record.status for a in res.approvals if a.record] == ["MITIGATED"]
    assert r12.xpending(sc.stream_key(STREAM_APPROVALS), CG_LIMITS)["pending"] == 0

    detail = client.get(f"/actions/{stop['action_request_id']}").json()
    assert detail["status"] == "MITIGATED" and detail["reason"].startswith("FTX")
    assert "no automatic execution" in detail["resolution_note"]
    # one approval action still pending -> limit stays RED_PENDING_APPROVAL
    stress = _limit(client.get("/limits").json(), "stress.worst_loss_to_equity")
    assert stress["status"] == "RED_PENDING_APPROVAL"
    hedge = next(a for a in pending if a["action_type"] == "hedge_suggestion")
    assert client.post(f"/actions/{hedge['action_request_id']}/decision",
                       json={"decision": "reject", "decided_by": "ayse.cro",
                             "reason": "hedge maliyeti yüksek"}).status_code == 200
    eng.process_once()
    stress = _limit(client.get("/limits").json(), "stress.worst_loss_to_equity")
    assert stress["status"] == "MITIGATED"
    statuses = {a["action_type"]: a["status"]
                for a in client.get("/actions", params={"limit_id":
                                    "stress.worst_loss_to_equity"}).json()["items"]}
    assert statuses == {"alert": "NOTIFIED", "stop_new_transfers": "MITIGATED",
                        "hedge_suggestion": "REJECTED"}
    # deciding an already resolved action -> 409
    assert client.post(url, json={"decision": "approve", "decided_by": "x", "reason": "y"}
                       ).status_code == 409


def test_alerts_and_expired_actions_cannot_be_decided(
    setup: tuple[TestClient, LimitEngine, StreamClient]
) -> None:
    client, eng, sc = setup
    _publish(sc, T0, worst=None, lcr="0.8")                       # LCR RED
    _publish(sc, T0 + timedelta(minutes=1), worst=None, lcr="3")  # back to GREEN -> EXPIRED
    eng.process_once()
    items = client.get("/actions").json()["items"]
    alert = next(a for a in items if a["action_type"] == "alert")
    expired = next(a for a in items if a["action_type"] == "withdrawal_slowdown")
    assert expired["status"] == "EXPIRED"
    body = {"decision": "approve", "decided_by": "x", "reason": "y"}
    r1 = client.post(f"/actions/{alert['action_request_id']}/decision", json=body)
    assert r1.status_code == 409 and "does not require approval" in r1.json()["detail"]["error"]
    r2 = client.post(f"/actions/{expired['action_request_id']}/decision", json=body)
    assert r2.status_code == 409 and r2.json()["detail"]["status"] == "EXPIRED"
    breaches = client.get("/breaches", params={"limit_id": "liquidity.lcr"}).json()["items"]
    assert [(b["previous_state"], b["new_state"]) for b in breaches] == [
        ("RED", "GREEN"), ("GREEN", "RED")
    ]


def test_read_endpoints_stay_read_only_and_decision_writes_only_decision_fields(
    setup: tuple[TestClient, LimitEngine, StreamClient], clean: str
) -> None:
    client, eng, sc = setup
    state = client.app.state.api
    with psycopg.connect(state.dsn) as conn:  # the api's read DSN rejects writes
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("UPDATE action_requests SET status = 'MITIGATED'")
    _publish(sc, T0, worst="2")
    eng.process_once()
    with psycopg.connect(clean) as conn:
        before = conn.execute(
            "SELECT id, status, status_as_of, message, target FROM action_requests "
            "WHERE action_type = 'hedge_suggestion'"
        ).fetchone()
    resp = client.post(f"/actions/{before[0]}/decision",
                       json={"decision": "reject", "decided_by": "ops", "reason": "no"})
    assert resp.status_code == 200
    with psycopg.connect(clean) as conn:
        after = conn.execute(
            "SELECT id, status, status_as_of, message, target, decision, decided_by, reason "
            "FROM action_requests WHERE id = %s", (before[0],)
        ).fetchone()
    assert after[:5] == before  # api never changes limit-engine owned fields
    assert after[5:] == ("reject", "ops", "no")


def test_decision_survives_lost_approvals_message(
    setup: tuple[TestClient, LimitEngine, StreamClient], clean: str, r12: redis.Redis
) -> None:
    client, eng, sc = setup
    _publish(sc, T0, worst="2")
    eng.process_once()
    aid = client.get("/actions", params={"status": "PENDING_APPROVAL"}).json()["items"][0][
        "action_request_id"]
    assert client.post(f"/actions/{aid}/decision",
                       json={"decision": "approve", "decided_by": "cro", "reason": "ok"}
                       ).status_code == 200
    r12.delete(sc.stream_key(STREAM_APPROVALS))  # Redis lost the approval
    eng2 = LimitEngine(stream_client=sc, dsn=clean, consumer_name="le-api-2")
    eng2.initialize()  # NFR-7: reconciles decided-but-pending rows from PG
    assert client.get(f"/actions/{aid}").json()["status"] == "MITIGATED"
