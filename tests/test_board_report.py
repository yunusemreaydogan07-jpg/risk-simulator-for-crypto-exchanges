"""Weekly board report (FR-7.3, ADR-0007): numbers from the system, commentary from a fake
LLM, number verification, fallback on failure, saved via POST /internal/notes."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import psycopg
import pytest
import redis
from fastapi.testclient import TestClient

from agent.board_report import (
    FALLBACK_COMMENTARY,
    NOTE_KIND,
    HttpApiReader,
    fmt_num,
    generate_board_report,
)
from agent.llm import ScriptedLLMClient, text_response
from agent.tools import NoteSink
from api.app import create_app
from api.notes import apply_week7_migrations
from events.migrations import ensure_test_database
from limits.engine import LimitEngine
from limits.store import apply_week5_migrations
from tests.test_limits import ADMIN_DSN, SEED_TIME, _real_risk_epoch

DB_NAME = "demoborsa_risk_test_agent_report"
REDIS_URL = "redis://localhost:6379/15"
RUN = "board-ftx"
EPOCH = SEED_TIME + timedelta(hours=1)
WEEK_END = SEED_TIME + timedelta(days=1)

GOOD = {
    "ozet": "Özsermaye 77,75 mn TL. offshore_ftx dondurulduğu için stres kaybı özsermayenin "
            "2,48 katına çıktı ve limit KIRMIZI oldu.",
    "one_cikanlar": ["En büyük karşı taraf maruziyeti 192,50 mn TL.", "LCR 3,22."],
    "izlenecekler": ["2 aksiyon insan onayı bekliyor; karar risk komitesindedir."],
}


@pytest.fixture(scope="module")
def pipeline() -> Iterator[str]:
    """One hourly epoch with FTX frozen through the REAL risk-engine and limit-engine."""
    dsn = ensure_test_database(ADMIN_DSN, DB_NAME)
    apply_week5_migrations(dsn)
    apply_week7_migrations(dsn)
    with psycopg.connect(dsn) as conn:
        conn.execute("TRUNCATE TABLE agent_notes, action_requests, limit_breaches "
                     "RESTART IDENTITY CASCADE")
    r = redis.Redis.from_url(REDIS_URL)
    r.flushdb()
    try:
        sc, out = _real_risk_epoch(dsn, r, RUN, EPOCH, frozen=("assets:offshore_ftx",))
        assert out and out[0].hourly
        eng = LimitEngine(stream_client=sc, dsn=dsn, consumer_name="le-board")
        eng.initialize()
        eng.process_once()
        yield dsn
    finally:
        r.flushdb()
        r.close()


@pytest.fixture()
def client(pipeline: str) -> Iterator[TestClient]:
    with psycopg.connect(pipeline) as conn:
        conn.execute("TRUNCATE TABLE agent_notes RESTART IDENTITY")
    app = create_app(dsn=pipeline, redis_url=REDIS_URL, run_id=RUN, internal_token="t0k")
    with TestClient(app) as c:
        yield c


def _metric(dsn: str, kind: str) -> dict[str, Any]:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT payload FROM metric_snapshots WHERE run_id=%s AND kind=%s "
            "ORDER BY as_of DESC LIMIT 1", (RUN, kind)).fetchone()
    assert row is not None
    return row[0]  # type: ignore[no-any-return]


def no_news(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
    return []


def test_report_numbers_come_from_the_system(pipeline: str, client: TestClient) -> None:
    from decimal import Decimal

    llm = ScriptedLLMClient([text_response(GOOD)])
    rep = generate_board_report(HttpApiReader(client), llm, WEEK_END)
    f = rep.facts
    val, st, cp, lcr = (
        _metric(pipeline, k) for k in ("valuation", "stress", "counterparty", "lcr")
    )
    mn = Decimal(1_000_000)
    assert f["ozsermaye"] == f"{fmt_num(Decimal(val['house_equity_try']) / mn)} mn TL"
    assert f["ozsermaye"] == "77,75 mn TL"
    assert f["toplam_varlik"] == f"{fmt_num(Decimal(val['total_assets_try']) / mn)} mn TL"
    assert f["stres_kayip_ozsermaye"] == fmt_num(Decimal(st["worst_loss_to_equity"])) == "2,48"
    assert f["stres_en_kotu_senaryo"] == st["worst_scenario"] == "ftx_counterparty_default"
    assert f["en_buyuk_maruziyet"] == "192,50 mn TL"
    assert f["en_buyuk_karsi_taraf"] == cp["max_exposure_counterparty"]
    assert f["lcr"] == fmt_num(Decimal(lcr["lcr"]))
    assert f["var_tarihsel"] == "yetersiz veri"  # one epoch: no VaR history
    assert (f["ihlal_sayisi"], f["kirmizi_ihlal_sayisi"]) == ("1", "1")
    assert (f["aksiyon_sayisi"], f["onay_bekleyen_aksiyon_sayisi"]) == ("3", "2")

    md = rep.markdown
    for key in ("ozsermaye", "toplam_varlik", "stres_kayip_ozsermaye", "en_buyuk_maruziyet",
                "lcr", "hhi"):
        assert f[key] in md
    assert "`stress.worst_loss_to_equity`" in md and "YEŞİL → KIRMIZI" in md
    assert "stop_new_transfers (PENDING_APPROVAL)" in md
    assert rep.ai_commentary_used and rep.attempts == 1
    assert rep.verification["passed"] and rep.report_verification["passed"]
    assert "192,50 mn TL" in md.split("## 7. Yorum (AI)")[1]

    # The model got the fact table, untrusted news wrapper, a schema, and NO tools.
    req = llm.requests[0]
    assert req["tools"] == [] and req["output_schema"] is not None
    prompt = req["messages"][0]["content"]
    assert "<facts>" in prompt and "<untrusted_news>" in prompt and "77,75 mn TL" in prompt


def test_no_look_ahead_week_before_the_data(client: TestClient) -> None:
    rep = generate_board_report(HttpApiReader(client), ScriptedLLMClient([text_response(
        {"ozet": "Veri yok.", "one_cikanlar": [], "izlenecekler": []})]),
        EPOCH - timedelta(minutes=1), news_loader=no_news)
    assert "ozsermaye" not in rep.facts and rep.facts["ihlal_sayisi"] == "0"
    assert "veri yok" in rep.markdown and "limit durum değişikliği olmadı" in rep.markdown


def test_unverified_number_is_retried_then_accepted(client: TestClient) -> None:
    bad = dict(GOOD, ozet="Özsermaye 81,30 mn TL; FTX maruziyeti 3,7 milyar TL.")
    llm = ScriptedLLMClient([text_response(bad), text_response(GOOD)])
    rep = generate_board_report(HttpApiReader(client), llm, WEEK_END, news_loader=no_news)
    assert rep.attempts == 2 and rep.ai_commentary_used and rep.verification["passed"]
    first = rep.attempt_log[0]["verification"]
    assert not first["passed"] and "81,30 (x1000000)" in first["unmatched"]
    retry_prompt = llm.requests[1]["messages"][0]["content"]
    assert "81,30" in retry_prompt and "<facts>" in retry_prompt
    assert "81,30" not in rep.markdown


def test_verification_failure_falls_back_to_template_only(client: TestClient) -> None:
    bad = dict(GOOD, one_cikanlar=["Hedge ile kayıp 12,5 mn TL'ye iner."])
    llm = ScriptedLLMClient([text_response(bad), text_response("bu JSON değil")])
    rep = generate_board_report(HttpApiReader(client), llm, WEEK_END, news_loader=no_news)
    assert not rep.ai_commentary_used and rep.commentary is None
    assert rep.attempts == 2 and rep.verification["ai_commentary_rejected"]
    assert FALLBACK_COMMENTARY in rep.markdown and "12,5" not in rep.markdown
    assert rep.report_verification["passed"]  # every number left is a system number
    assert "error" in rep.attempt_log[1]


def test_report_saved_as_board_report_note_idempotently(client: TestClient) -> None:
    rep = generate_board_report(HttpApiReader(client), ScriptedLLMClient([text_response(GOOD)]),
                                WEEK_END, news_loader=no_news)
    sink = NoteSink(client, token="t0k")
    first = sink.save(rep.note())
    assert first["created"] and first["note"]["kind"] == NOTE_KIND
    again = sink.save(rep.note())
    assert again["created"] is False and again["note"]["note_id"] == first["note"]["note_id"]
    listed = client.get("/notes", params={"kind": NOTE_KIND}).json()["items"]
    assert len(listed) == 1
    note = client.get(f"/notes/{listed[0]["note_id"]}").json()
    assert note["verification_passed"] is True
    assert note["note_markdown"] == rep.markdown
    assert re.search(r"2022-11-07", note["as_of"])
    assert client.post("/internal/notes", json=rep.note()).status_code == 403  # no token


def test_cli_offline_saves_note_without_api_key(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import agent.board_report as br

    monkeypatch.setattr(br.HttpApiReader, "from_url", classmethod(lambda cls, _u: cls(client)))
    monkeypatch.setenv("AGENT_INTERNAL_TOKEN", "t0k")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert br.main(["--week-ending", WEEK_END.isoformat(), "--llm", "offline"]) == 0
    assert "Çevrimdışı çalıştırma" in capsys.readouterr().out
    items = client.get("/notes", params={"kind": NOTE_KIND}).json()["items"]
    assert len(items) == 1 and items[0]["model"] == "offline"
