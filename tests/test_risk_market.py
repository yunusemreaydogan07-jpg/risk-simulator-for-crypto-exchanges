"""Unit tests for DemoBorsa market risk (FR-5.1, Hafta 4): NOP, VaR, ES, EWMA."""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from statistics import NormalDist

import psycopg
import pytest

from events.migrations import bootstrap_week2_accounts, ensure_test_database
from risk.market import (
    AlignedReturns,
    aligned_log_returns,
    compose_try_prices,
    compute_market_risk,
    compute_var,
    ewma_covariance,
    ewma_variance,
    ewma_volatility,
    historical_var_es,
    load_market_risk_config,
    log_returns,
    net_open_positions,
    parametric_var_es,
    portfolio_variance,
    resample_closes,
    sample_covariance,
)
from risk.market_models import MarketRiskConfig
from valuation.models import AssetValuation, PricePoint, ValuationSnapshot
from valuation.mtm import MarkToMarketEngine

REPO_ROOT = Path(__file__).resolve().parent.parent
ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
MARKET_TEST_DB_NAME = "demoborsa_risk_test_market"
SEED_PATH = REPO_ROOT / "seed.yaml"
LOCATIONS_PATH = REPO_ROOT / "config" / "locations.yaml"
PRICING_PATH = REPO_ROOT / "config" / "pricing.yaml"
MARKET_RISK_PATH = REPO_ROOT / "config" / "market_risk.yaml"

UTC = timezone.utc
HISTORY_START = datetime(2022, 1, 1, tzinfo=UTC)
Z99 = NormalDist().inv_cdf(0.99)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _cfg(**overrides: object) -> MarketRiskConfig:
    return MarketRiskConfig(**overrides)  # type: ignore[arg-type]


def _snapshot(
    positions: dict[str, tuple[str, str]],
    *,
    as_of: datetime,
    stale: dict[str, set[str]] | None = None,
    partial: bool = False,
) -> ValuationSnapshot:
    """Snapshot with house positions `{asset: (qty, price_try)}` and no customer side."""
    stale = stale or {}
    by_asset: dict[str, AssetValuation] = {}
    for asset, (qty, px) in positions.items():
        q, p = Decimal(qty), Decimal(px)
        s = stale.get(asset, set())
        by_asset[asset] = AssetValuation(
            asset=asset,
            price_try=p,
            assets_qty=q,
            assets_try=q * p,
            liabilities_qty=Decimal("0"),
            liabilities_try=Decimal("0"),
            house_equity_qty=q,
            house_equity_try=q * p,
            net_open_position_qty=q,
            net_open_position_try=q * p,
            stale=bool(s),
            stale_inputs=s,
        )
    all_stale: set[str] = set()
    for s in stale.values():
        all_stale |= s
    equity = sum((v.house_equity_try for v in by_asset.values()), Decimal("0"))
    return ValuationSnapshot(
        as_of=as_of,
        ledger_watermark=as_of,
        max_entry_id=1,
        total_assets_try=equity,
        customer_liabilities_try=Decimal("0"),
        house_equity_try=equity,
        by_location={},
        by_asset=by_asset,
        by_counterparty={},
        stale_inputs=all_stale,
        partial=partial,
    )


def _series_from_simple_returns(
    start_price: str, simple_returns: list[str], *, start: datetime = HISTORY_START,
    step: timedelta = timedelta(days=1),
) -> list[tuple[datetime, Decimal]]:
    px = Decimal(start_price)
    out = [(start, px)]
    for i, s in enumerate(simple_returns, start=1):
        px = px * (Decimal("1") + Decimal(s))
        out.append((start + i * step, px))
    return out


def _series_from_log_returns(
    start_price: str, log_rets: list[str], *, start: datetime = HISTORY_START,
    step: timedelta = timedelta(days=1),
) -> list[tuple[datetime, Decimal]]:
    px = Decimal(start_price)
    out = [(start, px)]
    for i, r in enumerate(log_rets, start=1):
        px = px * Decimal(r).exp()
        out.append((start + i * step, px))
    return out


def _deterministic_returns(n: int, seed: int, scale: str = "0.03") -> list[str]:
    """Reproducible pseudo-random log returns as decimal strings (LCG, no `random`)."""
    state = seed
    out: list[str] = []
    for _ in range(n):
        state = (1103515245 * state + 12345) % (2**31)
        u = Decimal(state) / Decimal(2**31) - Decimal("0.5")
        out.append(str((u * 2 * Decimal(scale)).quantize(Decimal("0.000001"))))
    return out


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_config_yaml_loads_defaults() -> None:
    cfg = load_market_risk_config(MARKET_RISK_PATH)
    assert cfg.confidence == Decimal("0.99")
    assert cfg.horizon_days == 1
    assert cfg.ewma_lambda == Decimal("0.94")
    assert cfg.sample_period_minutes == 1440
    assert cfg.methods == ("historical", "parametric", "parametric_ewma")
    assert cfg.is_intraday_sample is False


def test_config_validation_and_unquoted_yaml_floats() -> None:
    cfg = MarketRiskConfig.from_mapping({"confidence": 0.975, "ewma_lambda": 0.97})
    assert cfg.confidence == Decimal("0.975")
    assert cfg.ewma_lambda == Decimal("0.97")
    with pytest.raises(ValueError):
        MarketRiskConfig(ewma_lambda=Decimal("1"))
    with pytest.raises(ValueError):
        MarketRiskConfig(confidence=Decimal("1.0"))
    with pytest.raises(ValueError):
        MarketRiskConfig(sample_period_minutes=7)  # does not divide a day
    with pytest.raises(ValueError):
        MarketRiskConfig(methods=("monte_carlo",))


# ---------------------------------------------------------------------------
# Net open position
# ---------------------------------------------------------------------------


def test_net_open_position_long_short_and_try_excluded() -> None:
    as_of = datetime(2022, 11, 6, tzinfo=UTC)
    snap = _snapshot(
        {
            "BTC": ("10", "3500000"),
            "ETH": ("-20", "105000"),
            "SOL": ("0", "7000"),
            "TRY": ("20000000", "1"),
        },
        as_of=as_of,
    )
    rep = net_open_positions(snap)
    assert set(rep.positions) == {"BTC", "ETH", "SOL"}
    assert rep.positions["BTC"].direction == "long"
    assert rep.positions["ETH"].direction == "short"
    assert rep.positions["SOL"].direction == "flat"
    assert rep.base_currency_try == Decimal("20000000")
    assert rep.net_exposure_try == Decimal("35000000") - Decimal("2100000")
    assert rep.gross_long_try == Decimal("35000000")
    assert rep.gross_short_try == Decimal("2100000")
    assert rep.gross_exposure_try == Decimal("37100000")
    d = rep.to_dict()
    assert d["positions"]["ETH"]["exposure_try"] == "-2100000"
    assert d["as_of"] == as_of.isoformat()
    json.dumps(d)


# ---------------------------------------------------------------------------
# Resampling and returns
# ---------------------------------------------------------------------------


def test_resample_right_closed_buckets_and_no_lookahead() -> None:
    d0 = datetime(2022, 1, 1, tzinfo=UTC)
    series = [
        (d0 + timedelta(hours=1), Decimal("10")),
        (d0 + timedelta(hours=23), Decimal("11")),
        (d0 + timedelta(days=1), Decimal("12")),  # exactly midnight closes day 1
        (d0 + timedelta(days=1, minutes=1), Decimal("13")),
        (d0 + timedelta(days=2), Decimal("14")),
        (d0 + timedelta(days=2, hours=5), Decimal("99")),  # incomplete bucket
        (d0 + timedelta(days=5), Decimal("1")),  # after as_of
    ]
    as_of = d0 + timedelta(days=2, hours=6)
    closes = resample_closes(series, 1440, as_of)
    assert closes == [
        (d0 + timedelta(days=1), Decimal("12")),
        (d0 + timedelta(days=2), Decimal("14")),
    ]


def test_log_returns_skip_gaps_and_try_composition() -> None:
    d0 = datetime(2022, 1, 1, tzinfo=UTC)
    closes = [
        (d0, Decimal("100")),
        (d0 + timedelta(days=1), Decimal("110")),
        (d0 + timedelta(days=3), Decimal("121")),  # gap: no return d1->d3
        (d0 + timedelta(days=4), Decimal("100")),
    ]
    rets = log_returns(closes, 1440)
    assert [t for t, _ in rets] == [d0 + timedelta(days=1), d0 + timedelta(days=4)]
    assert rets[0][1] == pytest.approx(math.log(1.1), abs=1e-15)

    btc_usdt = [(d0, Decimal("100000")), (d0 + timedelta(days=1), Decimal("90000"))]
    usdt_try = [(d0, Decimal("35")), (d0 + timedelta(days=1), Decimal("36"))]
    composed = compose_try_prices(btc_usdt, usdt_try, 1440, d0 + timedelta(days=1))
    assert composed == [
        (d0, Decimal("3500000")),
        (d0 + timedelta(days=1), Decimal("3240000")),
    ]


def test_aligned_returns_intersection_and_missing_history() -> None:
    a = _series_from_log_returns("100", ["0.01", "0.02", "0.03"])
    b = _series_from_log_returns("50", ["0.01", "0.02", "0.03"])[:-1]
    as_of = HISTORY_START + timedelta(days=10)
    al = aligned_log_returns(
        {"A": a, "B": b, "TRY": [(HISTORY_START, Decimal("1"))]},
        ["A", "B", "TRY"],
        sample_period_minutes=1440,
        lookback_days=365,
        as_of=as_of,
    )
    assert al.assets == ("A", "B")
    assert al.observations == 2
    missing = aligned_log_returns(
        {"A": a}, ["A", "C"], sample_period_minutes=1440, lookback_days=365, as_of=as_of
    )
    assert missing.missing_history == ("C",)
    assert missing.observations == 0


# ---------------------------------------------------------------------------
# Historical VaR / ES
# ---------------------------------------------------------------------------


def test_historical_var_es_quantile_convention() -> None:
    losses = [float(i) for i in range(1, 101)]
    assert historical_var_es(losses, Decimal("0.99")) == (99.0, 99.5)
    losses_250 = [float(i) for i in range(1, 251)]
    var, es = historical_var_es(losses_250, Decimal("0.99"))
    assert var == 248.0  # ceil(247.5) = 248
    assert es == pytest.approx((248 + 249 + 250) / 3)
    # Tiny sample: VaR collapses onto the worst loss, ES == VaR.
    assert historical_var_es([1.0, 5.0, 3.0], Decimal("0.99")) == (5.0, 5.0)


def test_historical_var_es_full_revaluation_hand_check() -> None:
    """100 daily scenarios: worst -10%, second -8%, rest ±0.1% on a 1M TRY long."""
    simple = ["0.001", "-0.001"] * 49 + ["-0.10", "-0.08"]
    series = _series_from_simple_returns("1000000", simple)
    as_of = series[-1][0]
    snap = _snapshot({"BTC": ("1", "1000000")}, as_of=as_of)
    res = compute_var(
        net_open_positions(snap), {"BTC": series}, "historical", _cfg(min_observations=100)
    )
    assert res.observations == 100
    assert res.insufficient_data is False
    assert res.var_try == Decimal("80000.00")  # 2nd largest loss
    assert res.es_try == Decimal("90000.00")  # mean(100k, 80k)
    assert res.details["tail_rank"] == 99
    assert res.details["worst_loss_try"] == "100000.00"
    assert res.window_end == as_of


def test_historical_short_position_loses_on_rally() -> None:
    simple = ["0.001", "-0.001"] * 49 + ["0.20", "-0.30"]
    series = _series_from_simple_returns("100", simple)
    as_of = series[-1][0]
    snap = _snapshot({"ETH": ("-10000", "100")}, as_of=as_of)  # -1M TRY short
    res = compute_var(
        net_open_positions(snap), {"ETH": series}, "historical", _cfg(min_observations=100)
    )
    # Short loses 200k on the +20% day; 2nd worst loss is the +0.1% days (1,000 TRY).
    assert res.details["worst_loss_try"] == "200000.00"
    assert res.var_try == Decimal("1000.00")
    assert res.es_try == Decimal("100500.00")


# ---------------------------------------------------------------------------
# Parametric VaR (sample covariance) and EWMA
# ---------------------------------------------------------------------------


def test_parametric_two_asset_hand_computation() -> None:
    ra = ["0.01", "-0.01", "0.02", "-0.02"]
    rb = ["0.02", "-0.02", "0", "0"]
    al = AlignedReturns(
        assets=("A", "B"),
        times=tuple(HISTORY_START + timedelta(days=i) for i in range(1, 5)),
        returns={"A": tuple(float(x) for x in ra), "B": tuple(float(x) for x in rb)},
    )
    cov = sample_covariance(al)
    assert cov[("A", "A")] == pytest.approx(10e-4 / 3)
    assert cov[("B", "B")] == pytest.approx(8e-4 / 3)
    assert cov[("A", "B")] == pytest.approx(4e-4 / 3)
    w = {"A": 1_000_000.0, "B": -500_000.0}
    # σ² = 1e12·10e-4/3 + 2.5e11·8e-4/3 + 2·(1e6)(-5e5)·4e-4/3 = 8e8/3
    assert portfolio_variance(w, cov) == pytest.approx(8e8 / 3)
    sigma = math.sqrt(8e8 / 3)
    var, es = parametric_var_es(sigma, Decimal("0.99"))
    assert var == pytest.approx(Z99 * sigma)
    assert es == pytest.approx(sigma * NormalDist().pdf(Z99) / 0.01)

    # Same case end-to-end from TRY price series.
    sa = _series_from_log_returns("100", ra)
    sb = _series_from_log_returns("50", rb)
    as_of = sa[-1][0]
    snap = _snapshot({"A": ("10000", "100"), "B": ("-10000", "50")}, as_of=as_of)
    res = compute_var(
        net_open_positions(snap), {"A": sa, "B": sb}, "parametric", _cfg(min_observations=4)
    )
    assert res.observations == 4
    assert float(res.var_try) == pytest.approx(Z99 * sigma, abs=0.01)
    assert float(res.es_try) == pytest.approx(
        sigma * NormalDist().pdf(Z99) / 0.01, abs=0.01
    )
    assert res.time_scaling_factor == Decimal("1.000000000000")


def test_ewma_recursion_and_volatility() -> None:
    path = ewma_variance([0.01, -0.02, 0.03], 0.94)
    assert path[0] == pytest.approx(1e-4)
    assert path[1] == pytest.approx(0.94 * 1e-4 + 0.06 * 4e-4)
    assert path[2] == pytest.approx(0.94 * 1.18e-4 + 0.06 * 9e-4)
    assert path[2] == pytest.approx(1.6492e-4)

    series = _series_from_log_returns("100", ["0.01", "-0.02", "0.03"])
    vol = ewma_volatility("btc", series, series[-1][0], _cfg(min_observations=3))
    assert vol.asset == "BTC"
    assert vol.observations == 3
    assert float(vol.volatility_per_period) == pytest.approx(math.sqrt(1.6492e-4), abs=1e-12)
    assert float(vol.volatility_annualized) == pytest.approx(
        math.sqrt(1.6492e-4) * math.sqrt(365), abs=1e-11
    )

    al = AlignedReturns(
        assets=("A",), times=(HISTORY_START,) * 3, returns={"A": (0.01, -0.02, 0.03)}
    )
    assert ewma_covariance(al, 0.94)[("A", "A")] == pytest.approx(path[-1])


def test_ewma_reacts_faster_than_equal_weight_after_shock() -> None:
    calm = _deterministic_returns(120, seed=7, scale="0.01")
    rets = calm + ["-0.25"]
    series = _series_from_log_returns("1000", rets)
    as_of = series[-1][0]
    snap = _snapshot({"FTT": ("1000", "1000")}, as_of=as_of)
    pos = net_open_positions(snap)
    cfg = _cfg(min_observations=30)
    flat = compute_var(pos, {"FTT": series}, "parametric", cfg)
    ewma = compute_var(pos, {"FTT": series}, "parametric_ewma", cfg)
    assert ewma.details["ewma_lambda"] == "0.94"
    assert ewma.var_try > flat.var_try


def test_parametric_ewma_single_asset_and_intraday_sqrt_time_scaling() -> None:
    hourly = _deterministic_returns(72, seed=3, scale="0.005")
    series = _series_from_log_returns("100", hourly, step=timedelta(hours=1))
    as_of = series[-1][0]
    snap = _snapshot({"SOL": ("10000", "100")}, as_of=as_of)
    cfg = _cfg(sample_period_minutes=60, min_observations=30, lookback_days=30)
    assert cfg.is_intraday_sample
    res = compute_var(net_open_positions(snap), {"SOL": series}, "parametric_ewma", cfg)
    v = ewma_variance([float(x) for x in hourly], 0.94)[-1]
    expected = Z99 * 1_000_000 * math.sqrt(v) * math.sqrt(24)
    assert res.observations == 72
    assert float(res.time_scaling_factor) == pytest.approx(math.sqrt(24), abs=1e-12)
    assert float(res.var_try) == pytest.approx(expected, abs=0.01)


# ---------------------------------------------------------------------------
# Edge cases: insufficient data, zero position, staleness
# ---------------------------------------------------------------------------


def test_insufficient_data_never_crashes() -> None:
    series = _series_from_log_returns("100", ["0.01"] * 10)
    as_of = series[-1][0]
    snap = _snapshot({"BTC": ("1", "100"), "ETH": ("1", "100")}, as_of=as_of)
    report = compute_market_risk(snap, {"BTC": series}, _cfg())
    for method in ("historical", "parametric", "parametric_ewma"):
        r = report.var[method]
        assert r.insufficient_data is True
        assert r.var_try is None and r.es_try is None
        assert r.missing_history == ("ETH",)
    assert report.ewma_volatility["BTC"].insufficient_data is True

    snap_btc = _snapshot({"BTC": ("1", "100")}, as_of=as_of)
    r = compute_var(net_open_positions(snap_btc), {"BTC": series}, "historical", _cfg())
    assert r.insufficient_data is True
    assert r.observations == 10
    assert r.to_dict()["var_try"] is None

    # Empty history entirely
    r_empty = compute_var(net_open_positions(snap_btc), {}, "parametric", _cfg())
    assert r_empty.insufficient_data is True
    assert r_empty.missing_history == ("BTC",)


def test_zero_position_yields_zero_var() -> None:
    as_of = datetime(2022, 11, 6, tzinfo=UTC)
    snap = _snapshot({"SOL": ("0", "7000"), "TRY": ("1000", "1")}, as_of=as_of)
    report = compute_market_risk(snap, {}, _cfg())
    for r in report.var.values():
        assert r.zero_position is True
        assert r.insufficient_data is False
        assert r.var_try == Decimal("0.00")
        assert r.es_try == Decimal("0.00")
        assert r.exposure_try == Decimal("0")


def test_stale_inputs_and_partial_propagate() -> None:
    series = _series_from_log_returns("100", _deterministic_returns(40, seed=11))
    as_of = series[-1][0]
    snap = _snapshot(
        {"BTC": ("1", "100"), "ETH": ("0", "100")},
        as_of=as_of,
        stale={"BTC": {"USDT/TRY"}, "ETH": {"ETH"}},
        partial=True,
    )
    report = compute_market_risk(snap, {"BTC": series}, _cfg())
    hist = report.var["historical"]
    assert hist.stale_inputs == frozenset({"USDT/TRY"})  # flat ETH is not an input
    assert hist.partial is True
    assert hist.to_dict()["stale"] is True
    assert report.stale_inputs == frozenset({"USDT/TRY", "ETH"})
    assert report.net_open_positions.positions["BTC"].stale is True

    # Price history that stopped 5 days before as_of -> "history:BTC"
    later = as_of + timedelta(days=5)
    snap_late = _snapshot({"BTC": ("1", "100")}, as_of=later)
    r = compute_var(net_open_positions(snap_late), {"BTC": series}, "parametric", _cfg())
    assert "history:BTC" in r.stale_inputs


def test_future_observations_do_not_leak_into_var() -> None:
    series = _series_from_log_returns("100", _deterministic_returns(60, seed=5))
    as_of = series[-1][0]
    crash = series + [(as_of + timedelta(days=1), Decimal("1"))]
    snap = _snapshot({"BTC": ("10", "100")}, as_of=as_of)
    pos = net_open_positions(snap)
    for method in ("historical", "parametric", "parametric_ewma"):
        assert compute_var(pos, {"BTC": series}, method, _cfg()) == compute_var(
            pos, {"BTC": crash}, method, _cfg()
        )


# ---------------------------------------------------------------------------
# Determinism (NFR-3)
# ---------------------------------------------------------------------------


def test_market_risk_report_is_deterministic() -> None:
    assets = {"BTC": 1, "ETH": 2, "USDT": 3, "USDC": 4, "SOL": 5, "FTT": 6}
    history = {
        a: _series_from_log_returns("100", _deterministic_returns(200, seed=s))
        for a, s in assets.items()
    }
    as_of = history["BTC"][-1][0]
    snap = _snapshot(
        {
            "BTC": ("10", "3500000"),
            "ETH": ("50", "105000"),
            "USDT": ("200000", "35"),
            "USDC": ("-100000", "35"),
            "SOL": ("0", "7000"),
            "FTT": ("10000", "700"),
            "TRY": ("20000000", "1"),
        },
        as_of=as_of,
    )
    cfg = _cfg(lookback_days=150)
    first = compute_market_risk(snap, history, cfg).to_dict()
    reversed_history = {k: history[k] for k in reversed(list(history))}
    second = compute_market_risk(snap, reversed_history, cfg).to_dict()
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)

    for r in first["var"].values():
        assert r["observations"] == 150  # returns ending in (as_of - 150d, as_of]
        assert Decimal(r["es_try"]) >= Decimal(r["var_try"]) > 0
    assert set(first["ewma_volatility"]) == set(assets)
    assert first["config"]["confidence"] == "0.99"


# ---------------------------------------------------------------------------
# Seed balance sheet (PostgreSQL) -> net open position
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def seeded_market_db() -> str:
    dsn = ensure_test_database(ADMIN_DSN, MARKET_TEST_DB_NAME)
    bootstrap_week2_accounts(dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                TRUNCATE TABLE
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
    return dsn


def test_seed_snapshot_net_open_positions_and_var(seeded_market_db: str) -> None:
    engine = MarkToMarketEngine(pricing_config_path=PRICING_PATH)
    engine.load_from_ledger(seeded_market_db)
    t0 = datetime(2022, 11, 6, tzinfo=UTC)
    for (asset, quote), px in {
        ("BTC", "USDT"): "100000",
        ("ETH", "USDT"): "3000",
        ("USDC", "USDT"): "1",
        ("SOL", "USDT"): "200",
        ("FTT", "USDT"): "20",
        ("USDT", "TRY"): "35",
    }.items():
        engine.record_price_point(PricePoint(asset, quote, Decimal(px), t0, seq=1))
    snap = engine.compute_valuation(t0)

    rep = net_open_positions(snap)
    btc = rep.positions["BTC"]
    assert btc.qty == Decimal("10")
    assert btc.exposure_try == Decimal("35000000")
    assert btc.direction == "long"
    assert rep.positions["ETH"].qty == Decimal("50")
    assert rep.positions["USDT"].exposure_try == Decimal("7000000")
    assert rep.positions["USDC"].exposure_try == Decimal("3500000")
    assert rep.positions["FTT"].exposure_try == Decimal("7000000")
    assert rep.positions["SOL"].direction == "flat"
    assert "TRY" not in rep.positions
    assert rep.base_currency_try == Decimal("20000000")
    assert rep.net_exposure_try == Decimal("57750000")
    assert rep.net_exposure_try + rep.base_currency_try == snap.house_equity_try
    assert rep.gross_short_try == Decimal("0")
    # house inventory is the only equity account -> equals assets - liabilities
    for asset, av in snap.by_asset.items():
        assert av.house_equity_qty == av.net_open_position_qty, asset

    history = {
        a: _series_from_log_returns(
            "100", _deterministic_returns(120, seed=i + 1), start=t0 - timedelta(days=120)
        )
        for i, a in enumerate(["BTC", "ETH", "USDT", "USDC", "FTT"])
    }
    report = compute_market_risk(snap, history, load_market_risk_config(MARKET_RISK_PATH))
    assert report.stale_inputs == frozenset()
    for r in report.var.values():
        assert r.insufficient_data is False
        assert r.exposure_try == Decimal("57750000")
        assert Decimal("0") < r.var_try <= r.es_try < Decimal("57750000")
    json.dumps(report.to_dict())
