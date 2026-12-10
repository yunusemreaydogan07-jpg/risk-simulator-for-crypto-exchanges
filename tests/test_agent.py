"""agent-runner, LLM loop, read-only tools and number verification (Hafta 7; FR-7, NFR-9).

No network: every LLM is a ScriptedLLMClient / OfflineBreachLLM / fake SDK client. The api
runs in-process (TestClient) against PostgreSQL `demoborsa_risk_test_agent`; streams use
Redis `redis://localhost:6379/10`.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import redis
from fastapi.testclient import TestClient

from agent.llm import (
    DEFAULT_MODEL,
    AnthropicLLMClient,
    LLMError,
    LLMRefusalError,
    LLMResponse,
    LLMUnavailableError,
    ScriptedLLMClient,
    StructuredOutputError,
    ToolError,
    ToolSpec,
    complete_structured,
    run_tool_loop,
    text_response,
    tool_use_response,
)
from agent.runner import AgentConfig, AgentRunner, OfflineBreachLLM
from agent.tools import (
    READ_ONLY_TOOLS,
    ReadOnlyApi,
    assert_read_only,
    build_breach_tools,
)
from agent.verify import extract_numbers, verify_numbers
from api.app import create_app
from api.notes import apply_week7_migrations
from events.envelope import EventEnvelope
from events.migrations import ensure_test_database
from events.streams import CG_AGENT, STREAM_BREACHES, StreamClient
from limits.engine import LimitEngine
from tests.test_api_agent import (
    STRESS_LIMIT,
    T0,
    T1,
    build_scenario,
    clean_db,
    fake_news,
    publish_epoch,
)

ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
DB_NAME = "demoborsa_risk_test_agent"
REDIS_URL = "redis://localhost:6379/10"
RUN_ID = "agentrun"
REPO = Path(__file__).resolve().parent.parent
RUNNER_FILES = ("__init__.py", "llm.py", "tools.py", "verify.py", "runner.py", "prompts.py",
                "__main__.py")


# --------------------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def dsn() -> str:
    d = ensure_test_database(ADMIN_DSN, DB_NAME)
    apply_week7_migrations(d)
    return d


@pytest.fixture()
def r10() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(REDIS_URL)
    client.flushdb()
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


@pytest.fixture()
def env(dsn: str, r10: redis.Redis) -> Iterator[SimpleNamespace]:
    clean_db(dsn)
    sc = StreamClient(redis_client=r10, run_id=RUN_ID)
    eng = LimitEngine(stream_client=sc, dsn=dsn, consumer_name="le-agent")
    eng.initialize()
    app = create_app(dsn=dsn, redis_url=REDIS_URL, run_id=RUN_ID, news_loader=fake_news,
                     internal_token="")
    with TestClient(app) as client:
        yield SimpleNamespace(dsn=dsn, sc=sc, eng=eng, client=client, r=r10)


def _red(client: TestClient) -> dict[str, Any]:
    items = client.get("/breaches", params={"limit_id": STRESS_LIMIT}).json()["items"]
    return next(b for b in items if b["new_state"] == "RED")


def _runner(env: SimpleNamespace, llm: Any, **cfg: Any) -> AgentRunner:
    r = AgentRunner(stream_client=env.sc, llm=llm, api_http=env.client,
                    config=AgentConfig(**cfg), consumer_name="agent-test")
    r.initialize()
    return r


def _good_note(red: dict[str, Any]) -> dict[str, Any]:
    stop = next(a for a in red["actions"] if a["action_type"] == "stop_new_transfers")
    return {
        "baslik": "Stres kaybı / özsermaye kırmızı",
        "neden": "Stres kaybının özsermayeye oranı 1,4 oldu ve 1,0 kırmızı eşiğini 0,4 aştı.",
        "etki": ("Özsermaye 77,75 mn TL. offshore_ftx maruziyeti 192,50 mn TL, özsermayenin "
                 "2,48 katı ve toplam varlığın %9,08'i."),
        "oneri": [{"action_type": "stop_new_transfers",
                   "action_request_id": stop["action_request_id"],
                   "aciklama": "offshore_ftx'e yeni transferleri durdurma önerisi onay bekliyor."}],
        "veri_uyarilari": [],
    }


def _pending(env: SimpleNamespace) -> int:
    key = env.sc.stream_key(STREAM_BREACHES)
    return int(env.r.xpending(key, CG_AGENT)["pending"])





def _tool_turn(red: dict[str, Any]) -> LLMResponse:
    return tool_use_response(("get_limit_breach", {"breach_id": red["breach_id"]}),
                             ("get_exposure", {}))


# --------------------------------------------------------------------------------------
# agent-runner end to end (fake LLM, real api + Redis + PG)
# --------------------------------------------------------------------------------------


def test_red_breach_produces_verified_note(env: SimpleNamespace) -> None:
    build_scenario(env.dsn, env.sc, env.eng, RUN_ID, recover=False)
    red = _red(env.client)
    llm = ScriptedLLMClient([_tool_turn(red), text_response(_good_note(red))])
    res = _runner(env, llm).process_once()

    assert [o.status for o in res.outcomes] == ["saved"]
    out = res.outcomes[0]
    assert out.breach_id == red["breach_id"] and out.created and out.attempts == 1
    assert _pending(env) == 0
    # the model only ever saw the four read-only tools; the prompt carried no metric numbers
    for req in llm.requests:
        assert {t["name"] for t in req["tools"]} == set(READ_ONLY_TOOLS)
        assert req["output_schema"]["required"] == ["baslik", "neden", "etki", "oneri",
                                                    "veri_uyarilari"]
    prompt = llm.requests[0]["messages"][0]["content"]
    assert f"breach_id: {red['breach_id']}" in prompt and "1.4" not in prompt
    tool_results = llm.requests[1]["messages"][2]["content"]
    assert {b["type"] for b in tool_results} == {"tool_result"}

    note = env.client.get(f"/notes/{out.note_id}").json()
    assert note["kind"] == "breach_note" and note["verification_passed"] is True
    assert note["as_of"] == T1.isoformat() and note["limit_id"] == STRESS_LIMIT
    assert note["model"] == "fake-model" and note["attempts"] == 1
    assert [c["name"] for c in note["tool_calls"]] == ["get_limit_breach", "get_exposure"]
    assert note["tool_calls"][0]["output"]["breach"]["value"] == "1.4"
    v = note["verification"]
    assert v["unmatched"] == [] and v["checked_count"] >= 6
    assert {c["text"] for c in v["checked_numbers"]} >= {"1,4", "77,75", "192,50", "9,08"}
    md = note["note_markdown"]
    for part in ("### Neden", "### Etki", "### Öneri", "stop_new_transfers",
                 "durum: PENDING_APPROVAL", "Agent aksiyon almaz"):
        assert part in md


def test_unverifiable_number_is_rejected_and_regenerated(env: SimpleNamespace) -> None:
    build_scenario(env.dsn, env.sc, env.eng, RUN_ID, recover=False)
    red = _red(env.client)
    bad = _good_note(red)
    bad["etki"] = "Olası kayıp 999 mn TL ve özsermaye 77,75 mn TL."
    llm = ScriptedLLMClient([_tool_turn(red), text_response(bad),
                             text_response(_good_note(red))])
    res = _runner(env, llm).process_once()

    assert [o.status for o in res.outcomes] == ["saved"]
    assert res.outcomes[0].attempts == 2
    retry_prompt = llm.requests[2]["messages"][0]["content"]
    assert "REDDEDİLDİ" in retry_prompt and "999" in retry_prompt
    note = env.client.get(f"/notes/{res.outcomes[0].note_id}").json()
    assert note["verification_passed"] is True and note["attempts"] == 2
    hist = note["verification"]["history"]
    assert hist[0]["passed"] is False and hist[0]["unmatched"] == ["999 (x1000000)"]
    assert hist[1]["passed"] is True
    assert "999" not in note["note_markdown"]


def test_exhausted_retries_saved_as_failed_verification(env: SimpleNamespace) -> None:
    build_scenario(env.dsn, env.sc, env.eng, RUN_ID, recover=False)
    red = _red(env.client)
    bad = {**_good_note(red), "neden": "Oran 3,7 oldu."}
    llm = ScriptedLLMClient([_tool_turn(red), text_response(bad), text_response(bad)])
    res = _runner(env, llm, max_attempts=2).process_once()
    assert [o.status for o in res.outcomes] == ["saved_unverified"]
    note = env.client.get(f"/notes/{res.outcomes[0].note_id}").json()
    assert note["verification_passed"] is False
    assert note["verification"]["unmatched"] == ["3,7"]
    unverified = env.client.get("/notes", params={"verified": False}).json()["items"]
    assert [n["note_id"] for n in unverified] == [note["note_id"]]


def test_exhausted_retries_skip_mode_saves_nothing(env: SimpleNamespace) -> None:
    build_scenario(env.dsn, env.sc, env.eng, RUN_ID, recover=False)
    red = _red(env.client)
    bad = {**_good_note(red), "neden": "Oran 3,7 oldu."}
    llm = ScriptedLLMClient([_tool_turn(red), text_response(bad)])
    res = _runner(env, llm, max_attempts=1, on_failure="skip").process_once()
    assert [o.status for o in res.outcomes] == ["failed_skipped"]
    assert env.client.get("/notes").json()["items"] == []
    assert _pending(env) == 0


def test_recommendation_must_reference_breach_actions(env: SimpleNamespace) -> None:
    build_scenario(env.dsn, env.sc, env.eng, RUN_ID, recover=False)
    red = _red(env.client)
    wrong = _good_note(red)
    wrong["oneri"] = [{"action_type": "withdrawal_slowdown", "action_request_id": None,
                       "aciklama": "çekimleri yavaşlat"}]
    llm = ScriptedLLMClient([_tool_turn(red), text_response(wrong),
                             text_response(_good_note(red))])
    res = _runner(env, llm).process_once()
    assert res.outcomes[0].status == "saved" and res.outcomes[0].attempts == 2
    hist = res.outcomes[0].verification["history"]
    assert hist[0]["recommendation_errors"] == [
        "öneri türü withdrawal_slowdown bu ihlal için önerilmemiş"]
    assert "önerilmemiş" in llm.requests[2]["messages"][0]["content"]


def test_redelivered_breach_is_idempotent(env: SimpleNamespace) -> None:
    build_scenario(env.dsn, env.sc, env.eng, RUN_ID, recover=False)
    red = _red(env.client)
    llm = ScriptedLLMClient([_tool_turn(red), text_response(_good_note(red))])
    runner = _runner(env, llm)
    first = runner.process_once().outcomes[0]
    assert first.status == "saved"
    # limit-engine re-publishes the same transition (crash recovery) -> same event_id
    key = env.sc.stream_key(STREAM_BREACHES)
    for _mid, fields in env.r.xrange(key):
        env.r.xadd(key, fields)
    runner.llm = ScriptedLLMClient([])  # any LLM call would raise "script exhausted"
    again = runner.process_once()
    assert [o.status for o in again.outcomes] == ["exists"]
    assert again.outcomes[0].note_id == first.note_id
    assert len(env.client.get("/notes").json()["items"]) == 1
    assert _pending(env) == 0


def test_non_red_and_status_events_are_ignored(env: SimpleNamespace) -> None:
    build_scenario(env.dsn, env.sc, env.eng, RUN_ID, recover=True)  # RED then GREEN
    red = _red(env.client)
    llm = ScriptedLLMClient([_tool_turn(red), text_response(_good_note(red))])
    res = _runner(env, llm).process_once()
    assert [o.breach_id for o in res.outcomes] == [red["breach_id"]]  # GREEN + action events
    assert res.acked > 1 and _pending(env) == 0
    # the T2 recovery (actions EXPIRED) is invisible to the note: tools are pinned to T1
    note = env.client.get(f"/notes/{res.outcomes[0].note_id}").json()
    acts = note["tool_calls"][0]["output"]["breach"]["actions"]
    assert "EXPIRED" not in {a["status"] for a in acts}


def test_yellow_only_when_configured(env: SimpleNamespace) -> None:
    publish_epoch(env.dsn, env.sc, T0, RUN_ID, worst="0.2", ftt_price="450")
    publish_epoch(env.dsn, env.sc, T1, RUN_ID, worst="0.7", ftt_price="300")   # YELLOW
    env.eng.process_once()
    res = _runner(env, ScriptedLLMClient([])).process_once()
    assert res.outcomes == [] and _pending(env) == 0

    with pytest.raises(ValueError):
        AgentConfig(severities=frozenset({"GREEN"}))
    # replay the stream for a YELLOW-enabled consumer group member
    env.r.delete(env.sc.stream_key(STREAM_BREACHES))
    publish_epoch(env.dsn, env.sc, T1 + timedelta(hours=1), RUN_ID, worst="1.2",
                  ftt_price="200")
    env.eng.process_once()
    runner = _runner(env, OfflineBreachLLM(), severities=frozenset({"RED", "YELLOW"}))
    env.sc.ensure_group(STREAM_BREACHES, CG_AGENT)
    assert [o.status for o in runner.process_once().outcomes] == ["saved"]


def test_llm_outage_defers_message_until_recovery(env: SimpleNamespace) -> None:
    build_scenario(env.dsn, env.sc, env.eng, RUN_ID, recover=False)

    def down(_req: dict[str, Any]) -> LLMResponse:
        raise LLMUnavailableError("503")

    runner = _runner(env, ScriptedLLMClient(down))
    res = runner.process_once()
    assert res.deferred == 1 and res.outcomes == [] and _pending(env) == 1
    runner.llm = OfflineBreachLLM()
    rec = runner.recover_pending()
    assert [o.status for o in rec.outcomes] == ["saved"] and _pending(env) == 0


def test_offline_llm_writes_verified_note(env: SimpleNamespace) -> None:
    build_scenario(env.dsn, env.sc, env.eng, RUN_ID, recover=False)
    res = _runner(env, OfflineBreachLLM()).process_once()
    assert [o.status for o in res.outcomes] == ["saved"]
    note = env.client.get(f"/notes/{res.outcomes[0].note_id}").json()
    assert note["model"] == "offline-template" and note["verification_passed"] is True
    assert {o["action_type"] for o in note["structured"]["oneri"]} == {
        "stop_new_transfers", "hedge_suggestion", "alert"}


# --------------------------------------------------------------------------------------
# NFR-9: read-only tool list, no write path, no DB
# --------------------------------------------------------------------------------------


def _recording_api(calls: list[httpx.Request]) -> ReadOnlyApi:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"tool": "x", "as_of": None})

    return ReadOnlyApi(httpx.Client(transport=httpx.MockTransport(handler),
                                    base_url="http://api"))


def test_tool_list_is_exactly_the_read_only_tools() -> None:
    calls: list[httpx.Request] = []
    tools = build_breach_tools(_recording_api(calls), cap=T1)
    assert {t.name for t in tools} == set(READ_ONLY_TOOLS) == {
        "get_exposure", "get_limit_breach", "get_price_history", "get_news"}
    assert all(t.read_only for t in tools)
    assert_read_only(tools)
    for t in tools:
        t.handler({"asset": "BTC", "breach_id": 1} if t.name != "get_limit_breach"
                  else {"breach_id": 1})
    assert {r.method for r in calls} == {"GET"}
    assert all(r.url.path.startswith("/agent/tools/") for r in calls)

    with pytest.raises(PermissionError):
        assert_read_only([*tools, ToolSpec("approve_action", "x", {}, lambda _i: None)])
    with pytest.raises(PermissionError):
        assert_read_only([ToolSpec("get_exposure", "x", {}, lambda _i: None, read_only=False)])
    api = _recording_api(calls)
    for path in ("/internal/notes", "/actions/1/decision", "/notes"):
        with pytest.raises(PermissionError):
            api.get(path, {})
    assert not hasattr(api, "post")


def test_tools_clamp_to_breach_as_of() -> None:
    calls: list[httpx.Request] = []
    tools = {t.name: t for t in build_breach_tools(_recording_api(calls), cap=T1)}
    tools["get_exposure"].handler({"as_of": "2030-01-01T00:00:00+00:00"})
    tools["get_exposure"].handler({"as_of": T0.isoformat()})
    tools["get_price_history"].handler({"asset": "ftt", "lookback_hours": 6})
    tools["get_news"].handler({})
    tools["get_limit_breach"].handler({"limit_id": STRESS_LIMIT})
    params = [dict(r.url.params) for r in calls]
    assert params[0]["as_of"] == T1.isoformat()                 # future clamped
    assert params[1]["as_of"] == T0.isoformat()                 # past allowed
    assert params[2]["end"] == T1.isoformat() and params[2]["asset"] == "FTT"
    assert params[2]["start"] == (T1 - timedelta(hours=6)).isoformat()
    assert params[3]["as_of"] == T1.isoformat()
    assert params[4]["as_of"] == T1.isoformat()
    with pytest.raises(ToolError):
        tools["get_limit_breach"].handler({})
    with pytest.raises(ToolError):
        tools["get_price_history"].handler({"asset": "BTC", "interval": "7m"})


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_agent_runner_has_no_database_access() -> None:
    for name in RUNNER_FILES:
        path = REPO / "agent" / name
        src = path.read_text(encoding="utf-8")
        assert not (_imports(path) & {"psycopg", "psycopg2", "sqlalchemy", "asyncpg"}), name
        assert "DATABASE_URL" not in src and "psycopg" not in src, name
        assert not (_imports(path) & {"api", "limits", "risk", "ledger"}), name
    from agent.__main__ import main  # noqa: F401  (imports cleanly)
    import agent.__main__ as m

    src = (REPO / "agent" / "__main__.py").read_text(encoding="utf-8")
    assert "--dsn" not in src
    assert m.DEFAULT_API_URL


def test_runner_never_calls_decision_endpoint(env: SimpleNamespace) -> None:
    build_scenario(env.dsn, env.sc, env.eng, RUN_ID, recover=False)
    seen: list[tuple[str, str]] = []
    orig = env.client.request

    def spy(method: str, url: Any, *a: Any, **kw: Any) -> Any:
        seen.append((method.upper(), str(url)))
        return orig(method, url, *a, **kw)

    env.client.request = spy  # type: ignore[method-assign]
    try:
        assert _runner(env, OfflineBreachLLM()).process_once().outcomes[0].status == "saved"
    finally:
        env.client.request = orig  # type: ignore[method-assign]
    posts = [u for m, u in seen if m != "GET"]
    assert posts == ["/internal/notes"]
    assert not any("/actions" in u for _m, u in seen)
    assert {_red(env.client)["actions"][i]["decision"] for i in range(2)} == {None}


# --------------------------------------------------------------------------------------
# agent.llm
# --------------------------------------------------------------------------------------

ECHO = ToolSpec(
    "echo", "echo", {"type": "object", "properties": {"x": {"type": "string"}}},
    lambda i: {"echo": i.get("x"), "n": "42"},
)


def _boom(_i: dict[str, Any]) -> Any:
    raise ToolError("bad input")


def test_tool_loop_logs_calls_and_errors() -> None:
    llm = ScriptedLLMClient([
        tool_use_response(("echo", {"x": "a"}), ("missing", {}), ("boom", {})),
        text_response({"answer": "42"}),
    ])
    res = complete_structured(
        llm, system="s", prompt="p",
        schema={"type": "object", "properties": {"answer": {"type": "string"}},
                "required": ["answer"], "additionalProperties": False},
        tools=[ECHO, ToolSpec("boom", "b", {"type": "object"}, _boom)],
    )
    assert res.data == {"answer": "42"} and res.turns == 2
    assert [(c.name, c.is_error) for c in res.tool_calls] == [
        ("echo", False), ("missing", True), ("boom", True)]
    assert res.tool_calls[0].output == {"echo": "a", "n": "42"}
    results = llm.requests[1]["messages"][2]["content"]
    assert len(results) == 3                                  # one user message, all results
    assert results[1]["is_error"] is True and "unknown tool" in results[1]["content"]
    assert results[2]["content"] == "Error: bad input"
    assert json.loads(results[0]["content"]) == {"echo": "a", "n": "42"}


def test_structured_output_errors() -> None:
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"],
              "additionalProperties": False}
    with pytest.raises(StructuredOutputError):
        complete_structured(ScriptedLLMClient([text_response("not json")]), system="s",
                            prompt="p", schema=schema)
    with pytest.raises(StructuredOutputError):
        complete_structured(ScriptedLLMClient([text_response({"a": 1})]), system="s",
                            prompt="p", schema=schema)
    ok = complete_structured(ScriptedLLMClient([text_response('```json\n{"a": "x"}\n```')]),
                             system="s", prompt="p", schema=schema)
    assert ok.data == {"a": "x"} and ok.tool_calls == []
    refusal = LLMResponse(content=[], stop_reason="refusal",
                          stop_details={"category": "cyber"})
    with pytest.raises(LLMRefusalError):
        run_tool_loop(ScriptedLLMClient([refusal]), system="s", prompt="p")
    with pytest.raises(LLMError):
        run_tool_loop(ScriptedLLMClient([]), system="s", prompt="p")


class _FakeSDK:
    """Stands in for anthropic.Anthropic(): records the request, returns SDK-like blocks."""

    def __init__(self) -> None:
        self.kwargs: dict[str, Any] = {}
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        return SimpleNamespace(
            content=[SimpleNamespace(type="thinking", thinking=""),
                     SimpleNamespace(type="text", text='{"a": "x"}')],
            stop_reason="end_turn", model=kwargs["model"], stop_details=None,
            usage=SimpleNamespace(input_tokens=10, output_tokens=5,
                                  cache_read_input_tokens=0, cache_creation_input_tokens=0),
        )


def test_anthropic_client_request_shape_without_network() -> None:
    sdk = _FakeSDK()
    llm = AnthropicLLMClient(client=sdk)
    assert llm.model == DEFAULT_MODEL == "claude-opus-5-5"
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"],
              "additionalProperties": False}
    res = complete_structured(llm, system="sys", prompt="hi", schema=schema, tools=[ECHO])
    assert res.data == {"a": "x"} and res.model == "claude-opus-5-5"
    k = sdk.kwargs
    assert k["thinking"] == {"type": "adaptive"}
    assert k["output_config"] == {"effort": "high",
                                  "format": {"type": "json_schema", "schema": schema}}
    assert k["betas"] == ["server-side-fallback-2026-07-01"] and k["fallbacks"] == "default"
    assert k["cache_control"] == {"type": "ephemeral"} and k["system"] == "sys"
    assert [t["name"] for t in k["tools"]] == ["echo"]
    assert "temperature" not in k
    plain = AnthropicLLMClient(client=sdk, fallbacks=None, effort=None)
    plain.create(system="s", messages=[{"role": "user", "content": "x"}], tools=[],
                 output_schema=None, max_tokens=100)
    assert "betas" not in sdk.kwargs and "output_config" not in sdk.kwargs
    assert "tools" not in sdk.kwargs


# --------------------------------------------------------------------------------------
# agent.verify
# --------------------------------------------------------------------------------------

SOURCES = [{
    "max_exposure_try": "192500000", "max_exposure_to_equity": "2.4759",
    "share": "0.0908", "house_equity_try": "77750000", "lcr_den": "2043000000",
    "change_pct": "-33.33", "as_of": "2022-11-08T13:00:00+00:00", "count": 3,
    "message": "LCR 0.9 kırmızı eşiğin (1.0) altında.",
}]


@pytest.mark.parametrize("text", [
    "FTX maruziyeti 192,50 mn TL",            # Turkish decimal + mn scale
    "FTX maruziyeti 192.5 milyon TL",          # English decimal + milyon
    "maruziyet 0,19 milyar TL",                # milyar, rounded
    "özsermaye 77.750.000 TL",                 # Turkish thousands
    "özsermaye 77,750,000 TL",                 # English thousands
    "özsermayenin 2,48 katı",                  # rounding to shown precision
    "2,48x",                                   # glued multiplier suffix
    "toplam varlığın %9,08'i",                 # ratio as percent (prefix)
    "toplam varlığın 9.1%",                    # percent suffix, rounded
    "yüzde 9,08",                              # 'yüzde'
    "FTT %33,33 düştü",                         # already-a-percentage source, sign ignored
    "2.043 mn TL",                              # ambiguous 3-digit group read as decimal
    "LCR 0,9 ve eşik 1,0",                      # numbers inside a source string
    "2022-11-08 13:00 UTC itibarıyla",          # date in sources, time not checked
    "H7 ADR-0007 t-ftx-01 24h",                 # identifiers are not numbers
    "3 aksiyon önerildi",                       # small counting integer
])
def test_verify_accepts_formatting_variants(text: str) -> None:
    res = verify_numbers([text], SOURCES)
    assert res.passed, res.unmatched


@pytest.mark.parametrize("text,unmatched", [
    ("FTX maruziyeti 194 mn TL", ["194 (x1000000)"]),
    ("özsermayenin 2,5 katı ve 2,47 katı", ["2,47"]),
    ("toplam varlığın %9,2'si", ["%9,2"]),
    ("kayıp 55 milyon TL", ["55 (x1000000)"]),
    ("12 aksiyon", ["12"]),
    ("2022-11-09 tarihinde", ["2022-11-09"]),
])
def test_verify_rejects_invented_numbers(text: str, unmatched: list[str]) -> None:
    res = verify_numbers([text], SOURCES)
    assert not res.passed and res.unmatched == unmatched


def test_extract_numbers_readings() -> None:
    toks, dates = extract_numbers("1.234,56 TL, 1,234.56 TL, 2.043, %5, 3M USDT, 08.11.2022")
    assert dates == ["2022-11-08"]
    assert [t.text for t in toks] == ["1.234,56", "1,234.56", "2.043", "5", "3"]
    assert {r[0] for r in toks[2].readings} == {Decimal("2.043"), Decimal("2043")}
    assert toks[3].percent and str(toks[4].scale) == "1000000"


def test_verify_strict_without_trivial_ints() -> None:
    assert not verify_numbers(["3 aksiyon"], [{}], trivial_int_max=-1).passed
    assert verify_numbers(["3 aksiyon"], SOURCES, trivial_int_max=-1).passed  # count: 3


def test_utc_now_unused() -> None:
    # guard: the breach prompt is deterministic (no wall-clock timestamps -> cacheable)
    from agent.prompts import BREACH_SYSTEM_PROMPT, breach_user_prompt

    p = breach_user_prompt({"breach_id": 1, "limit_id": "x", "previous_state": "GREEN",
                            "new_state": "RED", "as_of": "2022-11-08T13:00:00+00:00"})
    assert p == breach_user_prompt({"breach_id": 1, "limit_id": "x",
                                    "previous_state": "GREEN", "new_state": "RED",
                                    "as_of": "2022-11-08T13:00:00+00:00"})
    assert str(datetime.now(timezone.utc).year) not in BREACH_SYSTEM_PROMPT
