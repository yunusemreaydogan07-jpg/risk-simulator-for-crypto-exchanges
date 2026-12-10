"""Week 6 stress engine (FR-5.4), what-if listing (FR-5.5) and the hourly `stress` provider.

Pure tests (no PostgreSQL / Redis): the seed balance sheet is built exactly as
`MarkToMarketEngine.get_account_balances()` would return it (helpers shared with
`tests/test_risk_liquidity.py`) and priced at the seed reference prices
(USDT/TRY = 35, equity = 77.75 mn TRY).
"""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from risk.engine import MetricProvider, RiskEngine
from risk.liquidity import compute_lcr, load_liquidity_config
from risk.liquidity_models import OpenTransfer
from risk.providers_stress import StressProvider
from risk.store import PersistResult
from risk.stress import (
    counterparty_exposures,
    herfindahl,
    load_stress_config,
    run_stress,
    what_if_listing,
)
from risk.stress_models import (
    ListingLocation,
    ListingSpec,
    StressConfig,
    StressScenario,
)
from tests.test_risk_liquidity import PRICES, balances, post, seed_ledger, snapshot
from valuation.models import PricePoint, ValuationSnapshot

UTC = timezone.utc
WED_11_LOCAL = datetime(2022, 11, 9, 8, 0, tzinfo=UTC)  # Wednesday 11:00 Istanbul
EQUITY = Decimal("77750000")
D = Decimal


def snap(
    as_of: datetime = WED_11_LOCAL,
    *,
    prices: dict[str, Decimal] | None = None,
    stale: dict[str, set[str]] | None = None,
    partial: bool = False,
) -> ValuationSnapshot:
    s = snapshot(as_of, prices=prices, stale=stale, partial=partial)
    usdt = (prices or PRICES)["USDT"]
    return dataclasses.replace(
        s, prices_used={"USDT/TRY": PricePoint("USDT", "TRY", usdt, as_of)}
    )


def seed_report(**kwargs: Any):
    ledger = kwargs.pop("ledger", None) or seed_ledger()
    s = kwargs.pop("snapshot", None) or snap()
    return run_stress(balances(ledger), s, **kwargs)


@pytest.fixture(scope="module")
def report():
    return seed_report()


# --------------------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------------------


def test_config_has_required_scenarios_and_validates() -> None:
    cfg = load_stress_config()
    names = [s.name for s in cfg.scenarios]
    for required in (
        "crypto_crash_30",
        "ftx_counterparty_default",
        "usdc_depeg_svb",
        "luna_style_contagion",
        "tr_bank_holiday",
        "combined_ftx_crisis",
    ):
        assert required in names
    combined = cfg.scenario("combined_ftx_crisis")
    assert combined.price_shocks["FTT"] == D("-0.80")
    assert combined.counterparty_defaults == {"assets:offshore_ftx": D("0")}
    assert combined.withdrawal_multiplier == D("5.0")
    assert combined.liquidity_multiplier == D("0.25")
    assert cfg.scenario("crypto_crash_30").correlation_mode == "stressed"
    assert cfg.signals[0].counterparty == "assets:offshore_ftx"

    with pytest.raises(ValueError):
        StressScenario(name="x", price_shocks={"BTC": "-1"})
    with pytest.raises(ValueError):
        StressScenario(name="x", depegs={"USDT": "0.9"})
    with pytest.raises(ValueError):
        StressScenario(name="x", counterparty_defaults={"offshore_ftx": "1.5"})
    with pytest.raises(ValueError):
        StressConfig.from_dict({"scenarios": {}})
    with pytest.raises(ValueError):
        StressConfig.from_dict(
            {
                "scenarios": {"a": {}},
                "counterparty_signals": [
                    {"counterparty": "x", "scenarios": ["missing"],
                     "rules": [{"when": "frozen", "weight": "1"}]}
                ],
            }
        )


def test_new_scenario_is_config_only_nfr13() -> None:
    cfg = StressConfig.from_dict(
        {
            "defaults": {"correlation": "stressed"},
            "scenarios": {
                "mm_1_default_half": {
                    "counterparty_defaults": {"mm_1": "0.5"},
                    "price_shocks": {"SOL": "-0.5"},
                }
            },
        }
    )
    rep = seed_report(config=cfg)
    r = rep.result("mm_1_default_half")
    # mm_1 holds 15 BTC + 1.5 mn USDT = 52.5 + 52.5 = 105 mn TRY; 50 % recovery.
    assert r.counterparty_loss_try == D("52500000")
    assert r.crypto_loss_try == 0  # house SOL position is flat
    assert rep.worst_scenario == "mm_1_default_half"


# --------------------------------------------------------------------------------------
# Hand-checkable seed results
# --------------------------------------------------------------------------------------


def test_seed_balance_sheet_and_base_lcr(report) -> None:
    assert report.total_assets_try == D("2120750000")
    assert report.customer_liabilities_try == D("2043000000")
    assert report.house_equity_try == EQUITY
    assert report.lcr_base is not None and report.lcr_base > D("4")


def test_ftx_counterparty_default_zero_recovery_is_2_48x_equity(report) -> None:
    r = report.result("ftx_counterparty_default")
    # 5,000,000 USDT × 35 + 25,000 FTT × 700 = 175 + 17.5 = 192.5 mn TRY (RFC §1 note).
    assert r.counterparty_loss_try == D("192500000")
    assert r.market_loss_try == 0
    assert r.loss_try == D("192500000")
    assert r.to_dict()["loss_to_equity"] == "2.47588424"
    assert r.insolvent
    assert r.post_stress_equity_try == D("-114750000")
    assert r.customer_shortfall_try == D("114750000")
    cp = r.by_counterparty["assets:offshore_ftx"]
    assert cp.defaulted and cp.recovery_rate == 0 and cp.loss_try == D("192500000")
    # In kind: USDT assets 10.2 mn - 5 mn lost = 5.2 mn vs 10 mn owed; FTT 0 vs 15,000.
    assert r.by_asset["USDT"].coverage_shortfall_qty == D("4800000")
    assert r.by_asset["FTT"].coverage_shortfall_qty == D("15000")
    # Baseline plausibility 0.10: the early-warning (weighted) loss is 19.25 mn.
    assert r.weighted_loss_try == D("19250000")
    assert "ftx_counterparty_default" in report.insolvent_scenarios
    assert report.worst_full_scenario == "ftx_counterparty_default"
    assert report.to_dict()["worst_full_loss_to_equity"] == "2.47588424"
    # Defaulted counterparty is frozen in the post-stress LCR.
    assert "assets:offshore_ftx" in r.frozen_counterparties
    assert r.lcr_post < report.lcr_base


def test_ftx_default_includes_in_transit_attribution() -> None:
    ledger = seed_ledger()
    # 1 mn USDT leaving offshore_ftx is in transit; its risk owner is still offshore_ftx.
    post(
        ledger,
        ("assets:offshore_ftx", "USDT", "-1000000"),
        ("assets:in_transit:offshore_ftx", "USDT", "1000000"),
    )
    r = seed_report(ledger=ledger).result("ftx_counterparty_default")
    assert r.counterparty_loss_try == D("192500000")
    cp = r.by_counterparty["assets:offshore_ftx"]
    assert cp.accounts == ("assets:in_transit:offshore_ftx", "assets:offshore_ftx")
    assert cp.exposure_try == D("192500000")


def test_crypto_crash_hits_only_house_net_positions(report) -> None:
    r = report.result("crypto_crash_30")
    # 10 BTC × 3.5 mn × 30 % + 50 ETH × 105k × 35 % + 0 SOL + 10k FTT × 700 × 50 %
    assert r.crypto_loss_try == D("10500000") + D("1837500") + D("0") + D("3500000")
    assert r.revaluation_loss_try == D("15837500")
    assert r.by_asset["SOL"].market_loss_try == 0
    # Customer BTC liabilities (300 BTC = 1,050 mn) fell by 315 mn but are owed in kind.
    assert r.post_stress_liabilities_try < report.customer_liabilities_try - D("315000000")
    # Full revaluation identity at rho = 1: assets' − liabilities' = equity − revaluation.
    assert r.post_stress_assets_try - r.post_stress_liabilities_try == (
        EQUITY - r.revaluation_loss_try
    )
    # Liquidation cost of the house position under liquidity × 0.5 is included.
    assert r.liquidation_cost_try > 0
    assert r.loss_try == r.revaluation_loss_try + r.liquidation_cost_try
    assert not r.insolvent
    assert r.stressed_alpha == D("0.40")


def test_usdc_depeg_loss_and_bank_halt(report) -> None:
    r = report.result("usdc_depeg_svb")
    # House holds 100k USDC net: 100,000 × 35 × (1 − 0.87) = 455,000 TRY.
    assert r.depeg_loss_try == D("455000")
    assert r.revaluation_loss_try == D("455000")
    assert r.by_asset["USDC"].stressed_price_try == D("30.45")
    assert r.lcr_post < report.lcr_base
    assert not r.insolvent


def test_luna_contagion_compounds_usdt_try_shock(report) -> None:
    r = report.result("luna_style_contagion")
    # BTC: −25 % then USDT/TRY −5 % → −28.75 %; USDT/USDC house legs lose 5 % (FX).
    assert r.by_asset["BTC"].market_loss_try == D("10062500")
    assert r.fx_loss_try == (D("200000") + D("100000")) * 35 * D("0.05")
    assert r.depeg_loss_try == 0
    assert r.revaluation_loss_try == D("15356250")


def test_bank_holiday_hits_lcr_not_solvency(report) -> None:
    r = report.result("tr_bank_holiday")
    assert r.revaluation_loss_try == 0 and r.loss_try == 0
    assert not r.insolvent
    assert r.lcr_post < report.lcr_base
    liq = load_liquidity_config()
    base = compute_lcr(balances(seed_ledger()), snap(), config=liq)
    # Banks (320 mn TRY) drop out of H; alpha × 1.5.
    expected_h = base.liquid_assets_try - D("320000000")
    assert r.liquid_assets_post_try == expected_h
    assert r.stressed_alpha == D("0.300")


def test_combined_ftx_crisis(report) -> None:
    r = report.result("combined_ftx_crisis")
    # FTT −80 %: house 10k FTT × 560 = 5.6 mn; default at stressed prices:
    # 5 mn USDT × 35 + 25k FTT × 140 = 178.5 mn.
    assert r.crypto_loss_try == D("5600000")
    assert r.counterparty_loss_try == D("178500000")
    assert r.revaluation_loss_try == D("184100000")
    assert r.loss_try == r.revaluation_loss_try + r.liquidation_cost_try
    assert r.insolvent
    assert r.stressed_alpha == D("1.00")
    assert r.lcr_post < D("1")


def test_post_stress_lcr_is_lower_for_every_scenario(report) -> None:
    for r in report.scenarios:
        assert r.lcr_post is not None and r.lcr_post < report.lcr_base, r.name


# --------------------------------------------------------------------------------------
# Correlation under stress (ADR-0006)
# --------------------------------------------------------------------------------------


def test_rho_one_vs_independent_ordering(report) -> None:
    r = report.result("crypto_crash_30")
    assert r.market_loss_comonotonic_try == D("15837500")
    # sqrt(10.5² + 1.8375² + 3.5²) mn ≈ 11.2195 mn
    assert r.to_dict()["market_loss_independent_try"] == "11219465.51"
    assert r.market_loss_independent_try < r.market_loss_comonotonic_try
    assert r.market_loss_try == r.market_loss_comonotonic_try

    indep = seed_report(rho_override=D("0"))
    ri = indep.result("crypto_crash_30")
    assert ri.scenario.correlation_mode == "independent"
    assert ri.crypto_loss_try == r.market_loss_independent_try
    half = seed_report(rho_override=D("0.5")).result("crypto_crash_30")
    assert ri.crypto_loss_try < half.crypto_loss_try < r.crypto_loss_try
    # Counterparty and depeg legs are not diversified.
    assert indep.result("ftx_counterparty_default").loss_try == D("192500000")
    assert indep.result("usdc_depeg_svb").depeg_loss_try == D("455000")


def test_gains_are_not_diversified() -> None:
    cfg = StressConfig.from_dict(
        {"scenarios": {"rally": {"price_shocks": {"BTC": "0.5"}, "correlation": "independent"}}}
    )
    r = seed_report(config=cfg).result("rally")
    assert r.crypto_loss_try == D("-17500000")  # 10 BTC × 3.5 mn × 50 % gain


# --------------------------------------------------------------------------------------
# Dynamic counterparty-stress signals
# --------------------------------------------------------------------------------------


def test_no_signal_at_seed(report) -> None:
    assert report.signals == ()
    assert report.worst_scenario == "ftx_counterparty_default"
    assert report.to_dict()["worst_loss_to_equity"] == "0.24758842"
    assert report.worst_loss_try == D("19250000")


def test_ftt_drop_50_raises_ftx_scenario() -> None:
    prices = dict(PRICES, FTT=D("350"))  # FTT/USDT 20 → 10 (−50 %)
    rep = seed_report(snapshot=snap(prices=prices))
    assert [(h.when, h.weight) for h in rep.signals] == [("token_drop", D("0.50"))]
    assert rep.signals[0].observed == D("0.5")
    r = rep.result("ftx_counterparty_default")
    assert r.base_weight == D("0.10") and r.scenario.weight == D("0.50")
    assert r.signals == ("assets:offshore_ftx:token_drop",)
    # 5 mn USDT × 35 + 25k FTT × 350 = 183.75 mn; weighted × 0.5 = 91.875 mn.
    assert r.loss_try == D("183750000")
    assert r.weighted_loss_try == D("91875000")
    assert rep.worst_scenario == "ftx_counterparty_default"
    assert rep.worst_loss_to_equity is not None and rep.worst_loss_to_equity > 1
    # The equity also absorbed the FTT mark-down already (snapshot equity is lower).
    assert rep.house_equity_try == EQUITY - D("3500000")
    # Unrelated scenarios are untouched.
    assert rep.result("crypto_crash_30").scenario.weight == 1

    deeper = seed_report(snapshot=snap(prices=dict(PRICES, FTT=D("140"))))
    assert deeper.result("ftx_counterparty_default").scenario.weight == D("0.80")
    mild = seed_report(snapshot=snap(prices=dict(PRICES, FTT=D("560"))))  # −20 %
    assert mild.signals == ()


def test_frozen_or_overdue_counterparty_raises_ftx_to_full_weight() -> None:
    rep = seed_report(frozen_counterparties=["offshore_ftx"])
    assert [h.when for h in rep.signals] == ["frozen"]
    assert rep.worst_scenario == "ftx_counterparty_default"
    assert rep.to_dict()["worst_loss_to_equity"] == "2.47588424"
    assert rep.lcr_base < seed_report().lcr_base

    transfer = OpenTransfer(
        correlation_id="t-1",
        source_account_code="assets:offshore_ftx",
        dest_account_code="assets:hot_wallet",
        in_transit_account_code="assets:in_transit:offshore_ftx",
        counterparty_ref="assets:offshore_ftx",
        asset="USDT",
        amount=D("1000000"),
        initiated_at=WED_11_LOCAL - timedelta(hours=3),
        expected_by=WED_11_LOCAL - timedelta(hours=2),
    )
    ledger = seed_ledger()
    post(
        ledger,
        ("assets:offshore_ftx", "USDT", "-1000000"),
        ("assets:in_transit:offshore_ftx", "USDT", "1000000"),
    )
    rep2 = seed_report(ledger=ledger, open_transfers=[transfer])
    assert "assets:offshore_ftx" in rep2.frozen_counterparties
    assert rep2.result("ftx_counterparty_default").scenario.weight == 1
    assert rep2.worst_loss_try == D("192500000")

    rep3 = seed_report(lcr_payload={"frozen_counterparties": ["assets:offshore_ftx"]})
    assert rep3.worst_loss_try == D("192500000")


def test_signal_can_lower_recovery() -> None:
    cfg = StressConfig.from_dict(
        {
            "scenarios": {
                "ftx": {"weight": "0.2", "counterparty_defaults": {"offshore_ftx": "0.9"}}
            },
            "counterparty_signals": [
                {
                    "counterparty": "offshore_ftx",
                    "native_token": "FTT",
                    "reference_price_usdt": "20",
                    "scenarios": ["ftx"],
                    "rules": [{"when": "token_drop", "threshold": "0.3", "recovery_rate": "0.4"}],
                }
            ],
        }
    )
    assert seed_report(config=cfg).result("ftx").loss_try == D("19250000")
    r = seed_report(config=cfg, snapshot=snap(prices=dict(PRICES, FTT=D("350")))).result("ftx")
    assert r.scenario.counterparty_defaults["assets:offshore_ftx"] == D("0.4")
    assert r.base_recovery["assets:offshore_ftx"] == D("0.9")
    assert r.loss_try == D("183750000") * D("0.6")
    assert r.scenario.weight == D("0.2")


# --------------------------------------------------------------------------------------
# What-if listing (FR-5.5)
# --------------------------------------------------------------------------------------


def test_herfindahl_hand_check() -> None:
    assert herfindahl({"a": D("50"), "b": D("50")}) == D("0.5")
    assert herfindahl({"a": D("100")}) == 1
    assert herfindahl({}) is None
    exp = counterparty_exposures(balances(seed_ledger()), PRICES)
    assert exp["assets:offshore_ftx"] == D("192500000")
    assert sum(exp.values()) == D("853750000")


def _listing(**overrides: Any) -> ListingSpec:
    data: dict[str, Any] = dict(
        asset="NEW",
        price_try=D("1000"),
        customer_deposits_qty=D("50000"),
        house_inventory_qty=D("5000"),
        locations=(
            ListingLocation(
                account_code="assets:new_exchange",
                share=D("1"),
                access_tier="instant_or_frozen",
                is_counterparty=True,
            ),
        ),
        haircut=D("0.30"),
        daily_volatility=D("0.08"),
        funding_account="assets:hot_wallet",
        funding_asset="USDT",
    )
    data.update(overrides)
    return ListingSpec(**data)


def test_what_if_listing_at_new_counterparty() -> None:
    res = what_if_listing(balances(seed_ledger()), snap(), _listing())
    b, a = res.before, res.after
    assert res.listed_value_try == D("55000000")
    # Funded from house USDT: equity unchanged, liabilities +50 mn, assets +50 mn net.
    assert a.house_equity_try == b.house_equity_try == EQUITY
    assert a.customer_liabilities_try - b.customer_liabilities_try == D("50000000")
    assert a.total_assets_try - b.total_assets_try == D("50000000")
    # Concentration: a new 55 mn counterparty joins the 853.75 mn book.
    assert a.counterparty_exposure_try["assets:new_exchange"] == D("55000000")
    assert a.counterparty_total_try == D("908750000")
    assert res.hhi_delta is not None
    expected_after = herfindahl(a.counterparty_exposure_try)
    assert a.hhi == expected_after
    assert b.largest_counterparty == a.largest_counterparty == "assets:offshore_ftx"
    # LCR: new asset (30 % haircut) adds less H than 0.2 × new liabilities at the
    # current ratio, and the USDT funding left the hot wallet → LCR falls.
    assert res.lcr_delta is not None and res.lcr_delta < 0
    # Stress: shock = −40 % × (8 % / 4 %) = −80 % in crypto_crash_30.
    assert res.asset_shocks["crypto_crash_30"] == D("-0.80")
    assert res.asset_shocks["luna_style_contagion"] == D("-0.95")  # floored at max_shock
    assert "usdc_depeg_svb" not in res.asset_shocks
    crash = "crypto_crash_30"
    crash_delta = a.scenario_losses_try[crash] - b.scenario_losses_try[crash]
    # 5,000 × 1,000 × 80 % = 4 mn revaluation; liquidation cost shifts slightly (smaller
    # house USDT position after funding, new NEW position to unwind).
    assert D("3900000") < crash_delta < D("4500000")
    # The new counterparty gets its own default scenario (weight 0.10, 0 % recovery).
    assert res.added_scenarios == ("whatif_default_new_exchange",)
    assert a.scenario_losses_try["whatif_default_new_exchange"] == D("55000000")
    assert b.scenario_losses_try["whatif_default_new_exchange"] == 0
    d = res.to_dict()
    assert d["deltas"]["house_equity_try"] == "0.00"
    # A small new counterparty dilutes the (offshore_ftx-led) book: HHI falls, even
    # though a new single-name default scenario appears — HHI alone is not enough.
    assert res.hhi_delta < 0 and d["deltas"]["hhi"].startswith("-")
    json.dumps(d)


def test_what_if_listing_self_custody_vs_counterparty_hhi() -> None:
    cold = _listing(
        locations=(ListingLocation(account_code="assets:cold_wallet", share=D("1")),),
        funding_account=None,
        funding_asset=None,
    )
    res = what_if_listing(balances(seed_ledger()), snap(), cold)
    assert res.hhi_delta == 0  # no counterparty exposure added
    assert res.added_scenarios == ()
    # Unfunded inventory = capital injection of 5 mn.
    assert res.after.house_equity_try - res.before.house_equity_try == D("5000000")

    ftx = _listing(
        locations=(ListingLocation(account_code="assets:offshore_ftx", share=D("1")),),
    )
    res2 = what_if_listing(balances(seed_ledger()), snap(), ftx)
    assert res2.hhi_delta is not None and res2.hhi_delta > 0
    assert res2.added_scenarios == ()
    # offshore_ftx default now also wipes the 55 mn listing.
    assert res2.after.scenario_losses_try["ftx_counterparty_default"] == D("247500000")

    with pytest.raises(ValueError):
        what_if_listing(balances(seed_ledger()), snap(), _listing(asset="BTC"))
    with pytest.raises(ValueError):
        _listing(locations=(ListingLocation(account_code="assets:cold_wallet", share=D("0.5")),))


def test_what_if_stablecoin_listing_price_usdt() -> None:
    stable = _listing(asset="DAI", price_try=None, price_usdt=D("1"), is_stablecoin=True,
                      daily_volatility=None)
    res = what_if_listing(balances(seed_ledger()), snap(), stable)
    assert res.price_try == D("35")
    assert res.asset_shocks == {}


# --------------------------------------------------------------------------------------
# Determinism, stale propagation, provider
# --------------------------------------------------------------------------------------


def test_determinism() -> None:
    a = json.dumps(seed_report().to_dict(), sort_keys=True)
    b = json.dumps(seed_report().to_dict(), sort_keys=True)
    assert a == b
    shuffled = list(reversed(balances(seed_ledger())))
    c = json.dumps(run_stress(shuffled, snap()).to_dict(), sort_keys=True)
    assert a == c


def test_stale_and_missing_prices_propagate() -> None:
    rep = seed_report(snapshot=snap(stale={"BTC": {"BTC"}}))
    assert "BTC" in rep.stale_inputs
    d = rep.to_dict()
    assert d["stale"] is True and "BTC" in d["stale_inputs"]
    assert all(s["stale"] for s in d["scenarios"].values())

    no_sol = {k: v for k, v in PRICES.items() if k != "SOL"}
    rep2 = seed_report(snapshot=snap(prices=no_sol))
    assert "SOL" in rep2.stale_inputs and rep2.partial


def test_report_payload_schema(report) -> None:
    d = report.to_dict()
    for key in (
        "as_of", "worst_loss_to_equity", "worst_loss_try", "worst_scenario",
        "worst_full_loss_to_equity", "worst_full_loss_try", "worst_full_scenario",
        "insolvent_scenarios", "scenarios", "signals", "house_equity_try", "lcr_base",
        "stale", "stale_inputs", "partial",
    ):
        assert key in d
    assert isinstance(d["worst_loss_to_equity"], str)
    Decimal(d["worst_loss_to_equity"])
    s = d["scenarios"]["crypto_crash_30"]
    for key in (
        "loss_try", "loss_to_equity", "weighted_loss_try", "post_stress_equity_try",
        "customer_shortfall_try", "lcr_post", "liquidation_cost_try", "by_asset",
        "by_counterparty", "market_loss_independent_try", "market_loss_comonotonic_try",
    ):
        assert key in s
    json.dumps(d)


def _ctx(as_of: datetime = WED_11_LOCAL) -> Any:
    bals = balances(seed_ledger())
    return SimpleNamespace(
        as_of=as_of,
        snapshot=snap(as_of),
        mtm=SimpleNamespace(get_account_balances=lambda: bals),
        is_hourly=True,
    )


def test_stress_provider_output() -> None:
    p = StressProvider(dsn=None)
    assert isinstance(p, MetricProvider)
    assert p.name == "stress" and p.schedule == "hourly"
    out = p.compute(_ctx())
    assert out.payload["open_transfers_source"] == "none"
    assert out.payload["worst_scenario"] == "ftx_counterparty_default"
    assert out.payload["worst_loss_to_equity"] == "0.24758842"
    assert out.payload["worst_loss_try"] == "19250000.00"
    assert out.stale_inputs == frozenset()
    p.close()

    frozen = StressProvider(dsn=None, frozen_counterparties=["offshore_ftx"]).compute(_ctx())
    assert frozen.payload["worst_loss_to_equity"] == "2.47588424"
    assert frozen.payload["static_frozen_counterparties"] == ["offshore_ftx"]

    fetched = StressProvider(transfers_fetcher=lambda _t: []).compute(_ctx())
    assert fetched.payload["open_transfers_source"] == "callable"


class _FakeStream:
    run_id = "stress-test"

    def __init__(self) -> None:
        self.published: list[Any] = []

    def publish(self, stream: str, envelope: Any) -> str:
        self.published.append(envelope)
        return f"{len(self.published)}-0"


class _FakeStore:
    def persist_epoch(self, *, rows, **_kw) -> PersistResult:  # type: ignore[no-untyped-def]
        return PersistResult(
            price_snapshot_id=1, price_snapshot_hash="h", rows=dict(rows),
            inserted=tuple(sorted(rows)),
        )


def test_stress_provider_runs_hourly_in_risk_engine() -> None:
    bals = balances(seed_ledger())
    valuation = SimpleNamespace(
        epoch_callback=None, engine=SimpleNamespace(get_account_balances=lambda: bals)
    )
    engine = RiskEngine(
        stream_client=_FakeStream(),  # type: ignore[arg-type]
        dsn=None,
        valuation=valuation,  # type: ignore[arg-type]
        store=_FakeStore(),  # type: ignore[arg-type]
        providers=[StressProvider(dsn=None)],
    )
    on_hour = datetime(2022, 11, 9, 8, 0, tzinfo=UTC)
    first = engine.process_snapshot(snap(on_hour))
    assert first.hourly and first.payload["kinds"] == ["stress"]
    assert first.payload["metrics"]["stress"]["worst_scenario"] == "ftx_counterparty_default"
    second = engine.process_snapshot(snap(on_hour + timedelta(minutes=1)))
    assert not second.hourly and second.payload["kinds"] == []
