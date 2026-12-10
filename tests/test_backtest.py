"""Week 6 backtest (FR-9.1–9.3): measurements, Kupiec/Basel math, harness determinism, report.

The end-to-end harness test runs a 3-hour FTX freeze window (PostgreSQL
`demoborsa_risk_test_backtest`, Redis db 14) twice and compares the outputs (NFR-3).
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import redis

from backtest.archive_data import (
    GapFilledPriceSeries,
    MonthlyKlineFetcher,
    compose_try_closes,
    load_closes,
    months_between,
)
from backtest.config import BacktestConfig, ScenarioBacktestSpec, load_backtest_config
from backtest.history import hash_normal, long_daily_series, pre_scenario_history
from backtest.measures import (
    AlarmEvent,
    SeriesPoint,
    false_alarms,
    first_alarm_after_start,
    first_alarms,
    lead_hours,
    value_at,
    worst_moments,
)
from backtest.replay import ReplayHarness, ReplayResult
from backtest.report import build_report, measure
from backtest.var_backtest import (
    basel_zone,
    binom_cdf,
    kupiec_pof,
    run_var_backtest,
    scenario_crisis_days,
)
from simulator.archive import CachedPriceSeries, SyntheticCrisisPriceSeries
from events.migrations import ensure_test_database
from simulator.models import ScenarioConfig, ScenarioShock, load_scenario

UTC = timezone.utc
T0 = datetime(2022, 11, 6, 0, 0, tzinfo=UTC)
D = Decimal
ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
BT_DB = "demoborsa_risk_test_backtest"
BT_REDIS = "redis://localhost:6379/14"


def ev(hours: float, limit: str, prev: str, new: str, value: str = "1") -> AlarmEvent:
    return AlarmEvent(T0 + timedelta(hours=hours), limit, prev, new, D(value))


# --------------------------------------------------------------------------------------
# Measurements
# --------------------------------------------------------------------------------------


def test_first_alarms_overall_and_per_limit() -> None:
    events = [
        ev(0, "counterparty.hhi", "GREEN", "YELLOW"),
        ev(10, "stress.worst_loss_to_equity", "GREEN", "YELLOW", "0.6"),
        ev(12, "data_quality.price_feed_stale", "GREEN", "YELLOW"),
        ev(20, "stress.worst_loss_to_equity", "YELLOW", "RED", "2.4"),
        ev(21, "counterparty.hhi", "YELLOW", "GREEN"),
        ev(30, "liquidity.lcr", "GREEN", "RED", "0.9"),
    ]
    fa = first_alarms(events, start=T0, exclude=["data_quality.price_feed_stale"])
    assert fa["*"]["YELLOW"].as_of == T0 and fa["*"]["YELLOW"].at_start
    assert fa["*"]["RED"].as_of == T0 + timedelta(hours=20)
    assert fa["stress.worst_loss_to_equity"]["YELLOW"].value == D("0.6")
    # Jumping GREEN -> RED counts as reaching YELLOW too.
    assert fa["liquidity.lcr"]["YELLOW"].as_of == fa["liquidity.lcr"]["RED"].as_of
    assert "data_quality.price_feed_stale" in fa  # per-limit kept, excluded from "*"
    new = first_alarm_after_start(events, "YELLOW", start=T0,
                                  exclude=["data_quality.price_feed_stale"])
    assert new is not None and new.limit_id == "stress.worst_loss_to_equity"


def test_lead_hours_and_value_at() -> None:
    collapse = T0 + timedelta(days=5)
    assert lead_hours(T0 + timedelta(hours=60), collapse) == D("60.00")
    assert lead_hours(collapse + timedelta(minutes=90), collapse) == D("-1.50")
    assert lead_hours(None, collapse) is None
    series = [
        SeriesPoint(T0 + timedelta(hours=h), {"lcr": D(v) if v else None})
        for h, v in ((0, "3"), (1, None), (2, "1.2"), (3, "0.8"))
    ]
    assert value_at(series, "lcr", T0 + timedelta(hours=1, minutes=30)) == D("3")
    assert value_at(series, "lcr", T0 + timedelta(hours=5)) == D("0.8")
    w = worst_moments(series)
    assert w["lcr"].value == D("0.8") and w["lcr"].as_of == T0 + timedelta(hours=3)
    assert w["stress_loss_to_equity"].value is None


def test_false_alarms_scaled_per_week() -> None:
    events = [
        ev(1, "counterparty.hhi", "GREEN", "YELLOW"),
        ev(2, "counterparty.hhi", "YELLOW", "RED"),
        ev(3, "counterparty.hhi", "RED", "GREEN"),
        ev(4, "liquidity.lcr", "GREEN", "YELLOW"),
        ev(5, "data_quality.price_feed_stale", "GREEN", "YELLOW"),
    ]
    fa = false_alarms(events, simulated_hours=D("24"),
                      exclude=["data_quality.price_feed_stale"])
    assert fa.alarms == 2 and fa.escalations == 3
    assert fa.per_week == D("14.00")  # 2 × 168 / 24
    assert fa.by_limit == {"counterparty.hhi": 1, "liquidity.lcr": 1}


# --------------------------------------------------------------------------------------
# Kupiec / Basel
# --------------------------------------------------------------------------------------


def test_kupiec_known_values() -> None:
    # Hand-computed: LR = -2[245 ln(.99/.98) + 5 ln(.01/.02)] = 1.95681, p = 0.16186
    k = kupiec_pof(250, 5, 0.01)
    assert k.lr == pytest.approx(1.956810, abs=1e-5)
    assert k.p_value == pytest.approx(0.161855, abs=1e-5)
    assert not k.reject
    # Zero exceedances: LR = -2 n ln(1-p) = 5.025168 > 3.841 -> reject (too conservative)
    k0 = kupiec_pof(250, 0, 0.01)
    assert k0.lr == pytest.approx(-2 * 250 * math.log(0.99), rel=1e-12)
    assert k0.reject and k0.p_value == pytest.approx(0.024982, abs=1e-5)
    # Exactly the expected rate: LR = 0
    assert kupiec_pof(500, 5, 0.01).lr == pytest.approx(0.0, abs=1e-12)
    assert kupiec_pof(250, 10, 0.01).reject
    with pytest.raises(ValueError):
        kupiec_pof(0, 0)


def test_basel_traffic_light() -> None:
    assert [basel_zone(x) for x in (0, 4, 5, 9, 10)] == [
        "green", "green", "yellow", "yellow", "red"
    ]
    # binomial cut-offs reproduce the 250-day table
    assert binom_cdf(4, 250, 0.01) < 0.95 <= binom_cdf(5, 250, 0.01)
    assert basel_zone(4, 251) == "green" and basel_zone(10, 251) == "red"


def test_var_backtest_on_synthetic_series_is_deterministic() -> None:
    series, crisis = long_daily_series(date(2022, 6, 1), date(2022, 11, 20),
                                       crisis_scenarios=[load_scenario("ftx")])
    assert date(2022, 11, 9) in crisis
    a = run_var_backtest(series, lookback_days=60, crisis_days=crisis)
    b = run_var_backtest(series, lookback_days=60, crisis_days=crisis)
    assert a.to_dict() == b.to_dict()
    s = a.summary()
    assert s["historical"]["n"] == len(a.observations) > 100
    assert s["historical"]["crisis_days"] >= 5
    assert all(o.var_try["historical"] is not None and o.var_try["historical"] > 0
               for o in a.observations)


def test_history_helpers_are_deterministic_and_end_at_start_price() -> None:
    assert hash_normal(1, "k", 3) == hash_normal(1, "k", 3) != hash_normal(1, "k", 4)
    end = T0
    h = pre_scenario_history(end, {"BTC": D("21000"), "USDC": D("1")}, D("18.6"), days=2)
    assert h["BTC"][-1] == (end, D("390600.00000000"))
    assert h["USDT"][-1] == (end, D("18.60000000"))
    assert len(h["BTC"]) == 49 and h["BTC"][0][0] == end - timedelta(days=2)
    assert h == pre_scenario_history(end, {"BTC": D("21000"), "USDC": D("1")}, D("18.6"), days=2)


def test_backtest_config_loads() -> None:
    cfg = load_backtest_config()
    ftx = cfg.scenario("ftx")
    assert ftx.collapse_time == datetime(2022, 11, 11, tzinfo=UTC)
    assert ftx.success_criterion and ftx.stress_signal_reference == "config"
    assert cfg.scenario("usdc").stress_signal_reference == "scenario_start"
    assert cfg.scenario("normal").collapse_time is None
    assert cfg.rebase_prices_to_seed and cfg.allow_download
    week = cfg.scenario("normal_week")
    assert week.base_scenario == "normal" and week.collapse_time is None
    assert week.window_end is not None and week.window_start is not None
    assert (week.window_end - week.window_start) == timedelta(days=7)


# --------------------------------------------------------------------------------------
# Archive data helpers (offline: hand-written kline CSVs)
# --------------------------------------------------------------------------------------


def _kline_row(t: datetime, close: str) -> str:
    ms = int(t.timestamp() * 1000)
    return f"{ms},{close},{close},{close},{close},1,{ms + 59_999},1,1,1,1,0\n"


def test_load_closes_restamps_candles_at_close_boundary(tmp_path: Path) -> None:
    f = MonthlyKlineFetcher(tmp_path, "1d")
    assert f.url_template.endswith("BTCUSDT-1d-{date:.7}.zip".replace("BTCUSDT", "{symbol}"))
    assert f.url_template.format(symbol="BTCUSDT", date="2022-10-01").endswith(
        "/monthly/klines/BTCUSDT/1d/BTCUSDT-1d-2022-10.zip")
    path = f.csv_path("history", "BTCUSDT", date(2022, 10, 1))
    path.parent.mkdir(parents=True)
    day = datetime(2022, 10, 30, tzinfo=UTC)
    path.write_text(_kline_row(day, "100") + _kline_row(day + timedelta(days=1), "110"))
    closes = load_closes(tmp_path, "BTCUSDT", "1d", day, day + timedelta(days=5),
                         allow_download=False)
    # The 30 Oct candle (open 00:00) closes at 31 Oct 00:00: no look-ahead.
    assert closes == [(day + timedelta(days=1), D("100")), (day + timedelta(days=2), D("110"))]
    assert months_between(date(2022, 11, 20), date(2023, 1, 2)) == [
        date(2022, 11, 1), date(2022, 12, 1), date(2023, 1, 1)]


def test_compose_try_closes_with_factors_and_constants() -> None:
    t = [T0 + timedelta(hours=i) for i in range(3)]
    usdt = {"BTC": [(t[0], D("20000")), (t[2], D("21000"))], "USDC": []}
    fx = [(t[0], D("18")), (t[1], D("18.5"))]
    hist, filled = compose_try_closes(
        {"BTC": usdt["BTC"]}, fx, t, constants_usdt={"USDC": D("1")},
        factors={"BTC": D("2"), "USDT": D("2")},
    )
    assert hist["USDT"] == [(t[0], D("36")), (t[1], D("37")), (t[2], D("37"))]
    # as-of join: BTC at t1 forward-fills 20000; × f_btc × (fx × f_usdt)
    assert [p for _, p in hist["BTC"]] == [D("1440000"), D("1480000"), D("1554000")]
    assert [p for _, p in hist["USDC"]] == [D("36"), D("37"), D("37")]
    assert filled == {"USDC": 3}


def test_gap_filled_series_uses_synthetic_only_before_first_archive_point() -> None:
    sc = load_scenario("usdc")
    listed = sc.start_time + timedelta(hours=2)
    series = {
        ("BTC", "USDT"): [(sc.start_time, D("20000"))],
        ("ETH", "USDT"): [(sc.start_time, D("1400"))],
        ("SOL", "USDT"): [(sc.start_time, D("18"))],
        ("USDT", "TRY"): [(sc.start_time, D("19"))],
        ("USDC", "USDT"): [(listed, D("0.91"))],
    }
    gap = GapFilledPriceSeries(CachedPriceSeries(sc, series=series),
                               SyntheticCrisisPriceSeries(sc, seed=1))
    early = gap.get_frame(sc.start_time + timedelta(minutes=30))
    assert ("USDC", "USDT") in early.derived_pairs
    assert abs(early.prices[("USDC", "USDT")] - D("1")) < D("0.01")
    late = gap.get_frame(listed + timedelta(minutes=5))
    assert late.prices[("USDC", "USDT")] == D("0.91")
    assert ("USDC", "USDT") not in late.derived_pairs
    assert late.prices[("FTT", "USDT")] == D("1.20")  # scenario fallback untouched
    (note,) = gap.describe_fills()
    assert note.startswith("USDC/USDT") and "00:30" in note


def test_scenario_crisis_days_cover_pnl_dates() -> None:
    days = scenario_crisis_days([load_scenario("ftx"), load_scenario("usdc")])
    assert date(2022, 11, 7) in days and date(2022, 11, 12) in days
    assert date(2022, 11, 6) not in days and len(days) == 6 + 4


def test_harness_resolves_derived_normal_week(harness: ReplayHarness) -> None:
    sc = harness.resolve_scenario("normal_week")
    assert sc.name == "normal_week" and sc.mode == "normal" and not sc.shocks
    assert sc.total_epochs() == 7 * 1440
    assert harness.resolve_scenario("ftx").name == "ftx"


# --------------------------------------------------------------------------------------
# End-to-end harness (PG + Redis)
# --------------------------------------------------------------------------------------


def _freeze_window() -> ScenarioConfig:
    base = load_scenario("ftx")
    return ScenarioConfig(
        name="ftx",
        description="3h FTX freeze window (backtest determinism)",
        mode="crisis",
        start_time=datetime(2022, 11, 7, 22, 0, tzinfo=UTC),
        end_time=datetime(2022, 11, 8, 1, 0, tzinfo=UTC),
        epoch_seconds=60,
        assets=base.assets,
        archive_pairs=base.archive_pairs,
        fallback_prices_usdt=base.fallback_prices_usdt,
        base_events_per_day=2880,
        shocks=(
            ScenarioShock(
                label="freeze",
                start_offset_minutes=60,
                withdrawal_multiplier=D("5.0"),
                deposit_multiplier=D("0.3"),
                frozen_accounts=("assets:offshore_ftx",),
                liquidity_spread_multiplier=D("4.0"),
            ),
        ),
    )


@pytest.fixture()
def bt_redis() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(BT_REDIS)
    client.flushdb()
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


@pytest.fixture(scope="module")
def harness(tmp_path_factory: pytest.TempPathFactory) -> ReplayHarness:
    # Empty cache + no download: the harness test is offline and independent of data/cache.
    cfg = dataclasses.replace(
        load_backtest_config(), database=BT_DB, redis_url=BT_REDIS, allow_download=False,
        cache_dir=tmp_path_factory.mktemp("bt-cache"),
    )
    dsn = ensure_test_database(ADMIN_DSN, BT_DB)
    return ReplayHarness(cfg, dsn=dsn, work_dir=tmp_path_factory.mktemp("bt-work"))


def test_harness_end_to_end_is_deterministic(harness: ReplayHarness, bt_redis: redis.Redis,
                                             tmp_path: Path) -> None:
    sc = _freeze_window()
    a = harness.run(sc, run_id="bt-det-a")
    bt_redis.flushdb()
    b = harness.run(sc, run_id="bt-det-b")

    assert a.price_source == "synthetic+rebased_to_seed"
    assert a.epochs == 180 and a.counts["metrics_messages"] == 180
    assert a.counts["hourly_runs"] == 3
    assert not a.notes or all("late" not in n for n in a.notes)
    # Seed ratios are reproduced at t0 after re-basing (FTX = 2.476× equity).
    t0 = a.series[0]
    full = t0.get("stress_full_loss_to_equity")
    assert full is not None and abs(full - D("2.4759")) < D("0.001")
    # Freeze at 23:00 -> recovery transfer OVERDUE after the 30 min SLA -> the next
    # hourly stress run (00:00) sees offshore_ftx frozen -> weight 1 -> RED.
    red = [x for x in a.alarms if x.limit_id == "stress.worst_loss_to_equity"
           and x.new_state == "RED"]
    assert red and red[0].as_of == datetime(2022, 11, 8, 0, 0, tzinfo=UTC)
    # NFR-3: identical alarms (times, values) and metric series across two runs.
    assert a.fingerprint() == b.fingerprint()

    path = tmp_path / "ftx.json"
    a.save(path)
    assert ReplayResult.load(path).fingerprint() == a.fingerprint()

    m = measure(a, harness.config.scenario("ftx"))
    assert m.first_red is not None and m.lead_red_h is not None and m.lead_red_h > 24


# --------------------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------------------


def _fake_result(name: str, alarms: list[AlarmEvent], hours: int = 48) -> ReplayResult:
    series = [
        SeriesPoint(T0 + timedelta(hours=h), {
            "lcr": D("3") - D(h) / D(30),
            "stress_loss_to_equity": D("0.25") + D(h) / D(40) if h % 1 == 0 else None,
            "stress_full_loss_to_equity": D("2.48"),
            "cp_max_exposure_to_equity": D("2.5") + D(h) / D(100),
            "house_equity_try": D("77750000") - D(h) * D("100000"),
            "es_to_equity": D("0.05"),
        })
        for h in range(hours)
    ]
    return ReplayResult(
        scenario=name, run_id=f"fake-{name}", seed=42, start_time=T0,
        end_time=T0 + timedelta(hours=hours - 1, minutes=59), epochs=hours * 60,
        full_scenario_epochs=hours * 60, price_source="synthetic+rebased_to_seed",
        history_source="synthetic", runtime_seconds=1.0, series=series, alarms=alarms,
        thresholds={"stress.worst_loss_to_equity": {"yellow": "0.5", "red": "1.0",
                                                    "direction": "above"},
                    "liquidity.lcr": {"yellow": "1.5", "red": "1.0", "direction": "below"}},
        signal_reference_usdt={"FTT": "20"},
        rebase_factors={"USDT/TRY": "1.88"},
    )


def test_report_generation_smoke(tmp_path: Path) -> None:
    cfg = dataclasses.replace(
        load_backtest_config(),
        scenarios={
            "ftx": ScenarioBacktestSpec("ftx", collapse_time=T0 + timedelta(hours=40),
                                        collapse_label="ref", success_criterion=True,
                                        secondary_time=T0 + timedelta(hours=30)),
            "normal": ScenarioBacktestSpec("normal"),
        },
    )
    assert isinstance(cfg, BacktestConfig)
    results = {
        "ftx": _fake_result("ftx", [ev(10, "stress.worst_loss_to_equity", "GREEN", "YELLOW"),
                                    ev(30, "stress.worst_loss_to_equity", "YELLOW", "RED")]),
        "normal": _fake_result("normal", [ev(5, "liquidity.lcr", "GREEN", "YELLOW")], 24),
    }
    series, crisis = long_daily_series(date(2022, 8, 1), date(2022, 11, 20),
                                       crisis_scenarios=[load_scenario("ftx")])
    var = run_var_backtest(series, lookback_days=40, crisis_days=crisis)
    pytest.importorskip("matplotlib")
    out = tmp_path / "results.md"
    text = build_report(results, var, cfg, out_path=out, charts_dir=tmp_path / "charts")
    assert out.read_text(encoding="utf-8") == text
    assert "# Hafta 6 — Backtest Sonuçları" in text
    assert "30.0 sa" in text  # first YELLOW 30 h before the reference
    assert "**GEÇTİ**" in text
    assert "Kupiec" in text and "synthetic" in text
    assert "7.00" in text  # 1 false alarm in 24 h -> 7 per week
    for png in ("ftx.png", "normal.png", "var_backtest.png"):
        assert (tmp_path / "charts" / png).stat().st_size > 1000
    assert "](charts/ftx.png)" in text
