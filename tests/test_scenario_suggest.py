"""News-driven stress scenario suggestions (FR-7.4, ADR-0007): proposals validate against the
production stress schema, are saved as a note and are NEVER applied to the config."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

import psycopg
import pytest
import yaml
from fastapi.testclient import TestClient

from agent.board_report import HttpApiReader
from agent.llm import ScriptedLLMClient, text_response
from agent.scenario_suggest import NOTE_KIND, suggest_scenarios
from agent.tools import NoteSink
from api.app import create_app
from risk.stress import load_stress_config
from risk.stress_models import DEFAULT_STRESS_CONFIG_PATH, StressConfig
from tests.test_board_report import REDIS_URL, RUN, pipeline  # noqa: F401 - fixture

AS_OF = datetime(2022, 11, 8, 13, 0, tzinfo=timezone.utc)  # after the halt, before the LOI


def proposal(name: str = "ftt_collapse_ftx_partial_recovery", **over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": name,
        "description": "Binance FTT satışı sonrası FTT çöküşü ve offshore_ftx kısmi temerrüdü.",
        "rationale": "Binance FTT satışını duyurdu ve FTX çekimleri durdu. offshore_ftx "
                     "maruziyeti 192,50 mn TL, özsermayenin 2,48 katı; FTT için %80 düşüş ve "
                     "%20 geri kazanım varsayılır.",
        "news_ids": ["ftx-2022-11-06-binance-ftt-sale", "ftx-2022-11-08-withdrawals-halted"],
        "weight": "0.5",
        "price_shocks": [{"asset": "FTT", "shock": "-0.80"}],
        "default_crypto_shock": None,
        "depegs": [],
        "usdt_try_shock": None,
        "counterparty_defaults": [{"counterparty": "assets:offshore_ftx", "recovery_rate": "0.2"}],
        "unreachable_tiers": [],
        "withdrawal_multiplier": "3",
        "liquidity_multiplier": "0.5",
        "correlation": "stressed",
        "include_liquidation_cost": False,
        "tags": ["counterparty"],
    }
    base.update(over)
    return base


@pytest.fixture()
def client(pipeline: str) -> Iterator[TestClient]:  # noqa: F811
    with psycopg.connect(pipeline) as conn:
        conn.execute("TRUNCATE TABLE agent_notes RESTART IDENTITY")
    app = create_app(dsn=pipeline, redis_url=REDIS_URL, run_id=RUN, internal_token="t0k")
    with TestClient(app) as c:
        yield c


def _sha() -> str:
    return hashlib.sha256(DEFAULT_STRESS_CONFIG_PATH.read_bytes()).hexdigest()


def test_valid_suggestion_matches_stress_schema_and_is_not_applied(client: TestClient) -> None:
    before_sha = _sha()
    before_names = [s.name for s in load_stress_config().scenarios]
    llm = ScriptedLLMClient([text_response({"suggestions": [proposal()]})])
    out = suggest_scenarios(HttpApiReader(client), llm, AS_OF)

    assert [a["name"] for a in out.accepted] == ["ftt_collapse_ftx_partial_recovery"]
    assert out.rejected == [] and out.verification["passed"]
    body = out.accepted[0]["yaml"]
    assert body["price_shocks"] == {"FTT": "-0.80"}
    assert body["counterparty_defaults"] == {"assets:offshore_ftx": "0.2"}
    assert "ai_suggested" in body["tags"]

    # The snippet is valid in the real config schema when (manually) merged ...
    raw = yaml.safe_load(DEFAULT_STRESS_CONFIG_PATH.read_text(encoding="utf-8"))
    raw["scenarios"].update(yaml.safe_load(out.yaml_snippet)["scenarios"])
    merged = StressConfig.from_dict(raw)
    sc = merged.scenario("ftt_collapse_ftx_partial_recovery")
    assert str(sc.price_shocks["FTT"]) == "-0.80" and sc.weight == sc.weight.__class__("0.5")
    # ... but nothing was applied: the file and the loaded engine config are untouched.
    assert _sha() == before_sha
    assert [s.name for s in load_stress_config().scenarios] == before_names
    assert "uygulanmadı" in out.markdown and "```yaml" in out.markdown

    # Exposure context came from the api, as_of-capped; prompt had only past news.
    assert out.context["house_equity"] == "77,75 mn TL"
    assert "assets:offshore_ftx" in {c["counterparty"] for c in out.context["counterparties"]}
    prompt = llm.requests[0]["messages"][0]["content"]
    assert "ftx-2022-11-08-withdrawals-halted" in prompt
    assert "ftx-2022-11-08-binance-loi" not in prompt  # 16:30 > as_of: no look-ahead
    assert "ftx-2022-11-11-chapter-11" not in prompt
    assert llm.requests[0]["tools"] == []

    sink = NoteSink(client, token="t0k")
    saved = sink.save(out.note())
    assert saved["created"] and saved["note"]["kind"] == NOTE_KIND
    note = client.get(f"/notes/{saved['note']['note_id']}").json()
    assert note["structured"]["applied"] is False and note["verification_passed"] is True
    assert _sha() == before_sha


@pytest.mark.parametrize(
    "bad, reason",
    [
        (proposal("crypto_crash_30"), "already exists"),
        (proposal("usdt_shock", price_shocks=[{"asset": "USDT", "shock": "-0.1"}]),
         "stress schema"),
        (proposal("heavy_weight", weight="1.5"), "stress schema"),
        (proposal("ghost_cp", counterparty_defaults=[
            {"counterparty": "assets:offshore_celsius", "recovery_rate": "0"}]),
         "unknown counterparty"),
        (proposal("bad tier", unreachable_tiers=["moon"]), "invalid name"),
        (proposal("future_news", news_ids=["ftx-2022-11-11-chapter-11"]), "future news"),
        (proposal("invented_number", rationale="FTX maruziyeti 450 mn TL'ye çıktı."),
         "unverified numbers"),
        (proposal("invented_in_desc", description="FTX kaybı 450 mn TL."),
         "unverified numbers"),
    ],
)
def test_invalid_suggestions_are_rejected(client: TestClient, bad: dict[str, Any],
                                          reason: str) -> None:
    llm = ScriptedLLMClient([text_response({"suggestions": [bad, proposal()]})])
    out = suggest_scenarios(HttpApiReader(client), llm, AS_OF)
    assert [a["name"] for a in out.accepted] == ["ftt_collapse_ftx_partial_recovery"]
    assert len(out.rejected) == 1
    assert any(reason in e for e in out.rejected[0]["errors"]), out.rejected[0]["errors"]
    assert out.verification["passed"]
    assert "450" not in out.markdown  # rejected proposals' text is not republished


def test_empty_suggestion_list_is_a_valid_outcome(client: TestClient) -> None:
    out = suggest_scenarios(HttpApiReader(client),
                            ScriptedLLMClient([text_response({"suggestions": []})]), AS_OF)
    assert out.accepted == [] and out.yaml_snippet == ""
    assert "geçerli yeni senaryo önerisi yok" in out.markdown
