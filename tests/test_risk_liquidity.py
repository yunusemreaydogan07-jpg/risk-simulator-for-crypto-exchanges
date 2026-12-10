"""Week 4 liquidity risk: crypto LCR, OVERDUE / frozen counterparties, slippage, synthetic depth.

Pure tests (no PostgreSQL / Redis): balances are built from seed.yaml exactly as
`MarkToMarketEngine.get_account_balances()` would return them, and prices come from a
`ValuationSnapshot` built at the seed reference prices.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from ingest.clients import OrderBookDepth
from risk.liquidity import (
    assess_access,
    business_open_time,
    compute_lcr,
    detect_overdue,
    estimate_slippage_try,
    fetch_open_transfers,
    lcr_band,
    load_liquidity_config,
    synthetic_order_book,
    walk_order_book,
)
from risk.liquidity_models import LiquidityConfig, OpenTransfer, TierRule
from valuation.models import AccountBalanceState, AssetValuation, ValuationSnapshot

REPO_ROOT = Path(__file__).resolve().parent.parent
SEED = yaml.safe_load((REPO_ROOT / "seed.yaml").read_text(encoding="utf-8"))
LOCATIONS = yaml.safe_load((REPO_ROOT / "config" / "locations.yaml").read_text(encoding="utf-8"))
PRICES = {k: Decimal(v) for k, v in SEED["reference_prices_try"].items()}

UTC = timezone.utc
# Europe/Istanbul = UTC+3 (no DST since 2016).
WED_11_LOCAL = datetime(2022, 11, 9, 8, 0, tzinfo=UTC)  # Wednesday 11:00 Istanbul
WED_23_LOCAL = datetime(2022, 11, 9, 20, 0, tzinfo=UTC)  # Wednesday 23:00 Istanbul
FRI_15_LOCAL = datetime(2022, 11, 11, 12, 0, tzinfo=UTC)  # Friday 15:00 Istanbul
FRI_1650_LOCAL = datetime(2022, 11, 11, 13, 50, tzinfo=UTC)  # Friday 16:50 Istanbul
SAT_22_LOCAL = datetime(2022, 11, 12, 19, 0, tzinfo=UTC)  # Saturday 22:00 Istanbul
SUN_10_LOCAL = datetime(2022, 11, 13, 7, 0, tzinfo=UTC)  # Sunday 10:00 Istanbul


# --------------------------------------------------------------------------------------
# Fixtures / builders
# --------------------------------------------------------------------------------------


def _account_meta() -> dict[str, dict]:
    meta = {a["code"]: dict(a) for a in SEED["accounts"]}
    for a in meta.values():
        a["counterparty_ref"] = a["code"] if a["is_counterparty"] else None
    for a in LOCATIONS["in_transit_accounts"]:
        meta[a["code"]] = dict(a)
    return meta


META = _account_meta()


def seed_ledger() -> dict[tuple[str, str], Decimal]:
    ledger: dict[tuple[str, str], Decimal] = {}
    for p in SEED["initial_postings"]:
        key = (p["account_code"], p["asset"])
        ledger[key] = ledger.get(key, Decimal("0")) + Decimal(p["amount"])
    return ledger


def post(ledger: dict[tuple[str, str], Decimal], *legs: tuple[str, str, str]) -> None:
    """Apply balanced signed legs (account, asset, amount) to the in-memory ledger."""
    for _asset in {leg[1] for leg in legs}:
        assert sum(Decimal(a) for _c, s, a in legs if s == _asset) == 0
    for code, asset, amount in legs:
        ledger[(code, asset)] = ledger.get((code, asset), Decimal("0")) + Decimal(amount)


def balances(ledger: dict[tuple[str, str], Decimal]) -> list[AccountBalanceState]:
    out = []
    for (code, asset), signed in sorted(ledger.items()):
        if signed == 0:
            continue
        m = META[code]
        out.append(
            AccountBalanceState(
                account_code=code,
                account_name=m["name"],
                account_type=m["account_type"],
                category=m["category"],
                access_tier=m["access_tier"],
                is_counterparty=m["is_counterparty"],
                counterparty_ref=m.get("counterparty_ref"),
                asset=asset,
                signed_balance=signed,
                normal_balance=signed if m["account_type"] == "asset" else -signed,
            )
        )
    return out


def snapshot(
    as_of: datetime,
    *,
    prices: dict[str, Decimal] | None = None,
    stale: dict[str, set[str]] | None = None,
    partial: bool = False,
) -> ValuationSnapshot:
    prices = PRICES if prices is None else prices
    stale = stale or {}
    zero = Decimal("0")
    by_asset = {
        a: AssetValuation(
            asset=a,
            price_try=px,
            assets_qty=zero,
            assets_try=zero,
            liabilities_qty=zero,
            liabilities_try=zero,
            house_equity_qty=zero,
            house_equity_try=zero,
            net_open_position_qty=zero,
            net_open_position_try=zero,
            stale=bool(stale.get(a)),
            stale_inputs=stale.get(a, set()),
        )
        for a, px in prices.items()
    }
    all_stale: set[str] = set().union(*stale.values()) if stale else set()
    return ValuationSnapshot(
        as_of=as_of,
        ledger_watermark=as_of,
        max_entry_id=1,
        total_assets_try=zero,
        customer_liabilities_try=zero,
        house_equity_try=zero,
        by_location={},
        by_asset=by_asset,
        by_counterparty={},
        stale_inputs=all_stale,
        partial=partial,
    )


@pytest.fixture(scope="module")
def cfg() -> LiquidityConfig:
    return load_liquidity_config()


def lcr_at(as_of: datetime, ledger=None, cfg=None, **kwargs):
    ledger = seed_ledger() if ledger is None else ledger
    return compute_lcr(balances(ledger), snapshot(as_of), config=cfg, **kwargs)


# --------------------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------------------


def test_config_loads_and_in_transit_is_not_configurable(cfg: LiquidityConfig) -> None:
    assert cfg.alpha == Decimal("0.20")
    assert cfg.horizon == timedelta(hours=24)
    assert cfg.red_below == Decimal("1.0")
    assert cfg.asset_haircut("FTT") == Decimal("0.50")
    assert cfg.asset_haircut("XYZ") == cfg.default_asset_haircut
    assert cfg.locations.route_slas_minutes["assets:cold_wallet"] == 360
    assert {"instant", "hours_6", "tr_business_hours", "t_plus_1", "variable",
            "instant_or_frozen"} <= set(cfg.tiers)
    with pytest.raises(ValueError):
        TierRule(tier="in_transit", mode="latency")
    with pytest.raises(ValueError):
        LiquidityConfig(alpha=Decimal("0"))
    with pytest.raises(ValueError):
        TierRule(tier="x", mode="latency", haircut=Decimal("1.5"))


def test_lcr_band_thresholds(cfg: LiquidityConfig) -> None:
    assert lcr_band(Decimal("0.99"), cfg) == "red"
    assert lcr_band(Decimal("1.0"), cfg) == "yellow"
    assert lcr_band(Decimal("1.49"), cfg) == "yellow"
    assert lcr_band(Decimal("1.5"), cfg) == "green"
    assert lcr_band(None, cfg) == "green"


# --------------------------------------------------------------------------------------
# Tier accessibility (as_of / event_time driven)
# --------------------------------------------------------------------------------------


def test_business_open_time_counts_tr_window(cfg: LiquidityConfig) -> None:
    bh = cfg.locations.business_hours
    # Wed 11:00 -> Thu 11:00 local: 6h (Wed 11-17) + 2h (Thu 09-11).
    assert business_open_time(bh, WED_11_LOCAL, WED_11_LOCAL + timedelta(hours=24)) == (
        timedelta(hours=8)
    )
    # Saturday 22:00 -> Sunday 22:00: nothing.
    assert business_open_time(bh, SAT_22_LOCAL, SAT_22_LOCAL + timedelta(hours=24)) == (
        timedelta(0)
    )


@pytest.mark.parametrize(
    ("as_of", "bank_status", "custody_status"),
    [
        (WED_11_LOCAL, "reachable", "reachable"),  # T+1 settles Thu 09:30 (< 24h)
        (WED_23_LOCAL, "deferred", "unreachable"),  # bank opens Thu 09:00; T+1 = Fri 09:30
        (FRI_15_LOCAL, "reachable", "unreachable"),  # T+1 = Mon 09:30
        (FRI_1650_LOCAL, "unreachable", "unreachable"),  # 10m left < 30m SLA, weekend next
        (SAT_22_LOCAL, "unreachable", "unreachable"),
        (SUN_10_LOCAL, "deferred", "unreachable"),  # Mon 09:00-10:00 inside horizon
    ],
)
def test_tier_access_rules(
    cfg: LiquidityConfig, as_of: datetime, bank_status: str, custody_status: str
) -> None:
    bank = assess_access("assets:tr_bank_a", "tr_business_hours", as_of, cfg)
    custody = assess_access("assets:custody_1", "t_plus_1", as_of, cfg)
    assert bank.status == bank_status
    assert custody.status == custody_status
    for verdict in (
        assess_access("assets:hot_wallet", "instant", as_of, cfg),
        assess_access("assets:cold_wallet", "hours_6", as_of, cfg),
        assess_access("assets:mm_1", "variable", as_of, cfg),
        assess_access("assets:offshore_ftx", "instant_or_frozen", as_of, cfg),
    ):
        assert verdict.status == "reachable"
    cold = assess_access("assets:cold_wallet", "hours_6", as_of, cfg)
    assert cold.available_at == as_of + timedelta(minutes=360)
    assert assess_access("assets:mm_1", "variable", as_of, cfg).haircut == Decimal("0.25")
    assert assess_access("x", "in_transit", as_of, cfg).status == "in_transit"
    assert assess_access("x", "mystery", as_of, cfg).status == "unknown_tier"


def test_wed_custody_settles_next_business_morning(cfg: LiquidityConfig) -> None:
    custody = assess_access("assets:custody_1", "t_plus_1", WED_11_LOCAL, cfg)
    assert custody.available_at == datetime(2022, 11, 10, 6, 30, tzinfo=UTC)  # Thu 09:30 TR


def test_latency_beyond_horizon_is_unreachable(cfg: LiquidityConfig) -> None:
    slow = replace(cfg, tiers={**cfg.tiers, "hours_6": TierRule(
        tier="hours_6", mode="latency", latency_minutes=25 * 60)})
    assert assess_access("assets:cold_wallet", "hours_6", WED_11_LOCAL, slow).status == (
        "unreachable"
    )


# --------------------------------------------------------------------------------------
# LCR on the seed balance sheet
# --------------------------------------------------------------------------------------


def test_seed_lcr_weekday_business_hour(cfg: LiquidityConfig) -> None:
    r = lcr_at(WED_11_LOCAL, cfg=cfg)
    assert r.customer_liabilities_try == Decimal("2043000000")  # SYSTEM_DESIGN Akış B L
    assert r.alpha == Decimal("0.20")
    assert r.stressed_outflow_try == Decimal("408600000")
    # H by hand: cold (BTC 840M*.95 + ETH 126M*.93 + SOL 56M*.85) + hot + banks + custody
    # + mm (25% tier haircut) + ftx (USDT 175M*.98 + FTT 17.5M*.5)
    cold = Decimal("840000000") * Decimal("0.95") + Decimal("126000000") * Decimal("0.93") \
        + Decimal("56000000") * Decimal("0.85")
    hot = Decimal("87500000") * Decimal("0.95") + Decimal("21000000") * Decimal("0.93") \
        + (Decimal("87500000") + Decimal("35000000")) * Decimal("0.98") \
        + Decimal("14000000") * Decimal("0.85")
    banks = Decimal("320000000")
    custody = Decimal("105000000") * Decimal("0.95") + Decimal("73500000") * Decimal("0.98")
    mm = (Decimal("52500000") * Decimal("0.95") + Decimal("52500000") * Decimal("0.98")
          + Decimal("15750000") * Decimal("0.93") + Decimal("42000000") * Decimal("0.98")) \
        * Decimal("0.75")
    ftx = Decimal("175000000") * Decimal("0.98") + Decimal("17500000") * Decimal("0.5")
    expected_h = cold + hot + banks + custody + mm + ftx
    assert r.liquid_assets_try == expected_h
    assert r.lcr == (expected_h / Decimal("408600000")).quantize(Decimal("0.00000001"))
    assert r.band == "green"
    # H < L, so LCR < 1/alpha (precondition of Akış B's "every withdrawal lowers LCR").
    assert r.lcr < 1 / r.alpha
    assert r.by_tier["tr_business_hours"].liquid_try == banks
    assert r.by_location["assets:tr_bank_a"].access.status == "reachable"
    assert r.by_location["assets:offshore_ftx"].by_asset_liquid_try["FTT"] == Decimal("8750000")
    assert r.by_asset["TRY"] == banks
    assert "liabilities:customer_pool" not in r.by_location
    assert "equity:house_inventory" not in r.by_location
    assert r.stale_inputs == frozenset() and not r.stale


def test_seed_lcr_saturday_night_excludes_banks_and_custody(cfg: LiquidityConfig) -> None:
    weekday = lcr_at(WED_11_LOCAL, cfg=cfg)
    saturday = lcr_at(SAT_22_LOCAL, cfg=cfg)
    for code in ("assets:tr_bank_a", "assets:tr_bank_b", "assets:custody_1"):
        assert saturday.by_location[code].access.status == "unreachable"
        assert saturday.by_location[code].liquid_try == 0
        assert saturday.by_location[code].gross_try == weekday.by_location[code].gross_try
    lost = (
        weekday.by_location["assets:tr_bank_a"].liquid_try
        + weekday.by_location["assets:tr_bank_b"].liquid_try
        + weekday.by_location["assets:custody_1"].liquid_try
    )
    assert weekday.liquid_assets_try - saturday.liquid_assets_try == lost
    assert saturday.lcr < weekday.lcr
    assert saturday.customer_liabilities_try == weekday.customer_liabilities_try


def test_weekday_night_bank_deferred_haircut_is_configurable(cfg: LiquidityConfig) -> None:
    base = lcr_at(WED_23_LOCAL, cfg=cfg)
    assert base.by_location["assets:tr_bank_a"].access.status == "deferred"
    assert base.by_location["assets:tr_bank_a"].liquid_try == Decimal("190000000")
    strict_rule = replace(cfg.tiers["tr_business_hours"], deferred_haircut=Decimal("0.5"))
    strict = replace(cfg, tiers={**cfg.tiers, "tr_business_hours": strict_rule})
    r = lcr_at(WED_23_LOCAL, cfg=strict)
    assert r.by_location["assets:tr_bank_a"].liquid_try == Decimal("95000000")
    assert base.liquid_assets_try - r.liquid_assets_try == Decimal("160000000")


def test_in_transit_counts_zero(cfg: LiquidityConfig) -> None:
    before = lcr_at(WED_11_LOCAL, cfg=cfg)
    ledger = seed_ledger()
    post(
        ledger,
        ("assets:offshore_ftx", "USDT", "-3000000"),
        ("assets:in_transit:offshore_ftx", "USDT", "3000000"),
    )
    after = lcr_at(WED_11_LOCAL, ledger, cfg=cfg)
    loc = after.by_location["assets:in_transit:offshore_ftx"]
    assert loc.access.status == "in_transit"
    assert loc.gross_try == Decimal("105000000")  # 3M x 35 (Akış C)
    assert loc.liquid_try == 0
    assert after.in_transit_try == Decimal("105000000")
    assert after.by_tier["in_transit"].liquid_try == 0
    assert before.liquid_assets_try - after.liquid_assets_try == Decimal("105000000") * Decimal(
        "0.98"
    )
    assert after.lcr < before.lcr


def _withdraw(ledger, asset: str, qty: str, location: str = "assets:hot_wallet") -> None:
    post(ledger, ("liabilities:customer_pool", asset, qty), (location, asset, f"-{qty}"))


def test_customer_withdrawal_lowers_lcr_akis_b(cfg: LiquidityConfig) -> None:
    """Akış B: 0.5 BTC withdrawal. SYSTEM_DESIGN derives the direction for dH = dW (no
    haircut): LCR falls iff H < L. With BTC haircut 0 the seed reproduces it exactly."""
    no_btc_haircut = replace(cfg, asset_haircuts={**cfg.asset_haircuts, "BTC": Decimal("0")})
    before = lcr_at(WED_11_LOCAL, cfg=no_btc_haircut)
    assert before.liquid_assets_try < before.customer_liabilities_try  # H < L
    ledger = seed_ledger()
    _withdraw(ledger, "BTC", "0.5")
    after = lcr_at(WED_11_LOCAL, ledger, cfg=no_btc_haircut)
    dw = Decimal("0.5") * Decimal("3500000")
    assert before.customer_liabilities_try - after.customer_liabilities_try == dw
    assert before.liquid_assets_try - after.liquid_assets_try == dw
    assert before.stressed_outflow_try - after.stressed_outflow_try == dw * Decimal("0.20")
    assert after.lcr < before.lcr


def test_withdrawals_lower_lcr_with_default_haircuts(cfg: LiquidityConfig) -> None:
    """Bank run in TRY / stablecoins keeps pushing the ratio down monotonically."""
    ledger = seed_ledger()
    prev = lcr_at(WED_11_LOCAL, ledger, cfg=cfg).lcr
    for asset, qty, loc in [
        ("USDT", "1000000", "assets:hot_wallet"),
        ("TRY", "20000000", "assets:tr_bank_a"),
        ("USDT", "1000000", "assets:hot_wallet"),
        ("TRY", "20000000", "assets:tr_bank_b"),
    ]:
        _withdraw(ledger, asset, qty, loc)
        nxt = lcr_at(WED_11_LOCAL, ledger, cfg=cfg).lcr
        assert nxt < prev
        prev = nxt


def test_haircut_withdrawal_direction_condition(cfg: LiquidityConfig) -> None:
    """Generalised Akış B: paying dW out of an asset with effective haircut h lowers H by
    (1-h)dW, so LCR falls iff H/L < 1-h. The near fully reserved seed has H/L ~ 0.973, hence
    a BTC (h=5%) withdrawal nudges LCR up while a USDT (h=2%) one lowers it (ADR-0008)."""
    base = lcr_at(WED_11_LOCAL, cfg=cfg)
    ratio = base.liquid_assets_try / base.customer_liabilities_try
    for asset, qty in (("BTC", "0.5"), ("USDT", "50000")):
        ledger = seed_ledger()
        _withdraw(ledger, asset, qty)
        after = lcr_at(WED_11_LOCAL, ledger, cfg=cfg)
        falls = ratio < 1 - cfg.asset_haircut(asset)
        assert (after.lcr < base.lcr) is falls
    assert ratio > Decimal("0.95")  # documents the BTC case above


# --------------------------------------------------------------------------------------
# OVERDUE / frozen counterparties (Akış C)
# --------------------------------------------------------------------------------------

T0 = datetime(2022, 11, 8, 0, 0, tzinfo=UTC)  # ftx freeze phase start


def ftx_transfer(expected_by: datetime = T0 + timedelta(minutes=30)) -> OpenTransfer:
    return OpenTransfer(
        correlation_id="ftx-withdraw-1",
        source_account_code="assets:offshore_ftx",
        dest_account_code="assets:hot_wallet",
        in_transit_account_code="assets:in_transit:offshore_ftx",
        counterparty_ref="assets:offshore_ftx",
        asset="USDT",
        amount=Decimal("3000000"),
        initiated_at=T0,
        expected_by=expected_by,
    )


def ftx_ledger() -> dict[tuple[str, str], Decimal]:
    ledger = seed_ledger()
    post(
        ledger,
        ("assets:offshore_ftx", "USDT", "-3000000"),
        ("assets:in_transit:offshore_ftx", "USDT", "3000000"),
    )
    return ledger


def test_overdue_freezes_offshore_ftx_and_drops_lcr_akis_c(cfg: LiquidityConfig) -> None:
    pre = lcr_at(T0 - timedelta(minutes=1), cfg=cfg)
    transfers = [ftx_transfer()]

    waiting = lcr_at(T0 + timedelta(minutes=10), ftx_ledger(), cfg=cfg, open_transfers=transfers)
    assert waiting.overdue == ()
    assert waiting.frozen_counterparties == frozenset()
    assert [a.transfer.correlation_id for a in waiting.expected_arrivals] == ["ftx-withdraw-1"]
    arrival = waiting.expected_arrivals[0]
    assert arrival.value_try == Decimal("105000000")
    assert arrival.due_in == timedelta(minutes=20)
    assert waiting.by_location["assets:offshore_ftx"].access.status == "reachable"
    assert waiting.lcr < pre.lcr  # 105M moved to in_transit (FR-1.4)

    # Exactly at expected_by: still not overdue (as_of > expected_by is strict).
    edge = lcr_at(T0 + timedelta(minutes=30), ftx_ledger(), cfg=cfg, open_transfers=transfers)
    assert edge.overdue == () and len(edge.expected_arrivals) == 1

    late = lcr_at(T0 + timedelta(minutes=31), ftx_ledger(), cfg=cfg, open_transfers=transfers)
    assert late.expected_arrivals == ()
    assert len(late.overdue) == 1
    od = late.overdue[0]
    assert od.overdue_by == timedelta(minutes=1)
    assert od.value_try == Decimal("105000000")
    assert late.frozen_counterparties == frozenset({"assets:offshore_ftx"})
    ftx = late.by_location["assets:offshore_ftx"]
    assert ftx.access.status == "frozen"
    assert ftx.liquid_try == 0
    assert ftx.gross_try == Decimal("2000000") * 35 + Decimal("25000") * 700
    remaining_liquid = waiting.by_location["assets:offshore_ftx"].liquid_try
    assert waiting.liquid_assets_try - late.liquid_assets_try == remaining_liquid
    assert late.lcr < waiting.lcr

    d = late.to_dict()
    assert d["overdue"][0]["status"] == "OVERDUE"
    assert d["overdue"][0]["overdue_seconds"] == 60
    assert d["frozen_counterparties"] == ["assets:offshore_ftx"]


def test_explicit_frozen_counterparty_accepts_bare_name(cfg: LiquidityConfig) -> None:
    r = lcr_at(WED_11_LOCAL, cfg=cfg, frozen_counterparties=["offshore_ftx"])
    assert r.frozen_counterparties == frozenset({"assets:offshore_ftx"})
    assert r.by_location["assets:offshore_ftx"].liquid_try == 0
    assert r.lcr < lcr_at(WED_11_LOCAL, cfg=cfg).lcr


def test_detect_overdue_rules() -> None:
    self_tr = OpenTransfer(
        correlation_id="cold-hot",
        source_account_code="assets:cold_wallet",
        dest_account_code="assets:hot_wallet",
        in_transit_account_code="assets:in_transit:self",
        counterparty_ref=None,
        asset="BTC",
        amount=Decimal("5"),
        initiated_at=T0,
        expected_by=T0 + timedelta(hours=6),
    )
    future = replace(ftx_transfer(), correlation_id="future", initiated_at=T0 + timedelta(days=1))
    later = replace(ftx_transfer(T0 + timedelta(hours=2)), correlation_id="b-later")
    report = detect_overdue([later, self_tr, ftx_transfer(), future], T0 + timedelta(hours=7))
    assert [o.transfer.correlation_id for o in report.overdue] == [
        "ftx-withdraw-1", "b-later", "cold-hot",
    ]
    assert report.expected_arrivals == ()
    # Self transfers never freeze a counterparty; future-initiated transfers are ignored.
    assert report.frozen_counterparties == frozenset({"assets:offshore_ftx"})

    graced = detect_overdue([ftx_transfer()], T0 + timedelta(minutes=40),
                            grace=timedelta(minutes=15))
    assert graced.overdue == () and len(graced.expected_arrivals) == 1
    no_freeze = detect_overdue([ftx_transfer()], T0 + timedelta(hours=1),
                               freeze_counterparty=False)
    assert len(no_freeze.overdue) == 1 and no_freeze.frozen_counterparties == frozenset()


def test_fetch_open_transfers_maps_rows() -> None:
    class _Col:
        def __init__(self, name: str) -> None:
            self.name = name

    class _Cur:
        description = [_Col(c) for c in (
            "correlation_id", "source_account_code", "dest_account_code",
            "in_transit_account_code", "counterparty_ref", "asset", "amount",
            "initiated_at", "expected_by",
        )]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params):
            self.params = params

        def fetchall(self):
            return [(
                "c1", "assets:offshore_ftx", "assets:hot_wallet",
                "assets:in_transit:offshore_ftx", "assets:offshore_ftx", "usdt",
                Decimal("3000000.000000000000000000"), T0, T0 + timedelta(minutes=30),
            )]

    class _Conn:
        def cursor(self):
            return _Cur()

    rows = fetch_open_transfers(_Conn(), T0 + timedelta(hours=1))
    assert len(rows) == 1 and rows[0].correlation_id == "c1"
    assert rows[0].asset == "USDT"
    assert rows[0].amount == Decimal("3000000")
    assert rows[0].counterparty_ref == "assets:offshore_ftx"


# --------------------------------------------------------------------------------------
# Stale propagation
# --------------------------------------------------------------------------------------


def test_stale_inputs_propagate_from_valuation(cfg: LiquidityConfig) -> None:
    snap = snapshot(WED_11_LOCAL, stale={"FTT": {"FTT"}, "BTC": {"USDT/TRY"}}, partial=True)
    r = compute_lcr(balances(seed_ledger()), snap, config=cfg)
    assert r.stale and r.stale_inputs == frozenset({"FTT", "USDT/TRY"})
    assert r.partial is True
    assert r.to_dict()["stale_inputs"] == ["FTT", "USDT/TRY"]

    # A missing price is itself a stale input and contributes 0 (never optimistic).
    prices = {k: v for k, v in PRICES.items() if k != "SOL"}
    r2 = compute_lcr(balances(seed_ledger()), snapshot(WED_11_LOCAL, prices=prices), config=cfg)
    assert "SOL" in r2.stale_inputs
    assert r2.by_asset["SOL"] == 0


def test_lcr_result_is_json_serializable_and_deterministic(cfg: LiquidityConfig) -> None:
    a = lcr_at(T0 + timedelta(hours=1), ftx_ledger(), cfg=cfg, open_transfers=[ftx_transfer()])
    b = lcr_at(T0 + timedelta(hours=1), ftx_ledger(), cfg=cfg, open_transfers=[ftx_transfer()])
    da, db = a.to_dict(), b.to_dict()
    assert da == db
    text = json.dumps(da)
    assert '"lcr": "' in text
    assert da["as_of"] == "2022-11-08T01:00:00+00:00"
    assert da["by_location"]["assets:tr_bank_a"]["access"]["status"] in (
        "reachable", "deferred", "unreachable",
    )


# --------------------------------------------------------------------------------------
# Order-book slippage
# --------------------------------------------------------------------------------------

BOOK_TIME = datetime(2022, 11, 8, 12, 0, tzinfo=UTC)


def hand_book() -> OrderBookDepth:
    return OrderBookDepth(
        source="test",
        asset="BTC",
        quote_asset="USDT",
        event_time=BOOK_TIME,
        bids=[(Decimal("99"), Decimal("2")), (Decimal("100"), Decimal("1")),
              (Decimal("98"), Decimal("3")), (Decimal("97.5"), Decimal("0"))],
        asks=[(Decimal("101"), Decimal("1")), (Decimal("102"), Decimal("2"))],
    )


def test_walk_order_book_sell_exact_vwap() -> None:
    r = walk_order_book(hand_book(), Decimal("4"), "sell")
    # 1 @100 + 2 @99 + 1 @98 = 396 -> VWAP 99
    assert r.mid == Decimal("100.5")
    assert r.filled_qty == Decimal("4") and r.unfilled_qty == 0
    assert r.notional_quote == Decimal("396")
    assert r.vwap == Decimal("99")
    assert r.best_price == Decimal("100") and r.worst_price == Decimal("98")
    assert r.levels_consumed == 3
    assert r.cost_quote == Decimal("6")  # 4 * 100.5 - 396
    # (100.5 - 99) / 100.5 * 1e4 = 149.253731343... bps
    assert r.slippage_bps == Decimal("149.253731")
    assert not r.insufficient_depth


def test_walk_order_book_buy_and_non_terminating_vwap() -> None:
    r = walk_order_book(hand_book(), "2", "buy")
    # 1 @101 + 1 @102 = 203 -> VWAP 101.5; vs mid 100.5 -> +99.502487... bps
    assert r.vwap == Decimal("101.5")
    assert r.slippage_bps == Decimal("99.502488")
    assert r.cost_quote == Decimal("2")
    r3 = walk_order_book(hand_book(), Decimal("3"), "buy")
    # 101 + 2*102 = 305 / 3 = 101.666... -> 18 dp
    assert r3.vwap == Decimal("101.666666666666666667")


def test_walk_order_book_insufficient_depth() -> None:
    r = walk_order_book(hand_book(), Decimal("10"), "sell")
    assert r.insufficient_depth
    assert r.filled_qty == Decimal("6")
    assert r.unfilled_qty == Decimal("4")
    assert r.notional_quote == Decimal("100") + Decimal("198") + Decimal("294")
    empty = OrderBookDepth(source="t", asset="BTC", quote_asset="USDT", event_time=BOOK_TIME,
                           bids=[], asks=[(Decimal("101"), Decimal("1"))])
    none_filled = walk_order_book(empty, Decimal("1"), "sell")
    assert none_filled.filled_qty == 0 and none_filled.vwap is None
    assert none_filled.insufficient_depth and none_filled.slippage_bps is None
    with pytest.raises(ValueError):
        walk_order_book(OrderBookDepth(source="t", asset="BTC", quote_asset="USDT",
                                       event_time=BOOK_TIME, bids=[], asks=[]), 1)
    with pytest.raises(ValueError):
        walk_order_book(hand_book(), Decimal("-1"))


def test_estimate_slippage_for_try_notional() -> None:
    # Sell 13,860 TRY of BTC at MTM 3,465 TRY/BTC (= 99 USDT * 35) -> 4 BTC.
    r = estimate_slippage_try(
        hand_book(), Decimal("13860"), asset_price_try=Decimal("3465"),
        quote_price_try=Decimal("35"),
    )
    assert r.requested_qty == Decimal("4")
    assert r.vwap == Decimal("99")
    assert r.notional_try == Decimal("13860")
    assert r.cost_try == Decimal("210")  # 6 USDT * 35
    assert Decimal(r.to_dict()["cost_try"]) == Decimal("210")


# --------------------------------------------------------------------------------------
# Synthetic depth (ADR-0008)
# --------------------------------------------------------------------------------------


def test_synthetic_book_is_deterministic_and_shaped(cfg: LiquidityConfig) -> None:
    a = synthetic_order_book("BTC", Decimal("20000"), BOOK_TIME, config=cfg)
    b = synthetic_order_book("BTC", Decimal("20000"), BOOK_TIME, config=cfg)
    assert a == b
    p = cfg.depth_params("BTC")
    assert len(a.bids) == len(a.asks) == p.levels
    # best bid/ask at mid -/+ half spread (0.5 bps)
    assert a.bids[0][0] == Decimal("19999")
    assert a.asks[0][0] == Decimal("20001")
    assert all(a.bids[i][0] > a.bids[i + 1][0] for i in range(len(a.bids) - 1))
    assert all(a.asks[i][0] < a.asks[i + 1][0] for i in range(len(a.asks) - 1))
    # level quote notional decays geometrically
    n0 = a.bids[0][0] * a.bids[0][1]
    n1 = a.bids[1][0] * a.bids[1][1]
    assert abs(n0 - p.base_depth_quote) < Decimal("0.001")
    assert abs(n1 - p.base_depth_quote * p.decay) < Decimal("0.001")
    assert all(isinstance(px, Decimal) and isinstance(q, Decimal) for px, q in a.bids)


def test_synthetic_crisis_multiplier_increases_slippage(cfg: LiquidityConfig) -> None:
    normal = synthetic_order_book("BTC", Decimal("20000"), BOOK_TIME, config=cfg)
    crisis = synthetic_order_book("BTC", Decimal("20000"), BOOK_TIME, config=cfg,
                                  liquidity_multiplier=Decimal("0.25"))
    depth_n = sum(q for _p, q in normal.bids)
    depth_c = sum(q for _p, q in crisis.bids)
    assert depth_c < depth_n * Decimal("0.26")
    # default spread multiplier = 1 / m = 4 -> half spread 2 bps
    assert crisis.bids[0][0] == Decimal("19996")

    qty = Decimal("300")  # ~6M USDT
    rn = walk_order_book(normal, qty, "sell")
    rc = walk_order_book(crisis, qty, "sell")
    assert not rn.insufficient_depth
    assert rc.slippage_bps > rn.slippage_bps * 4
    # explicit spread multiplier (scenario liquidity_spread_multiplier) is honoured
    wide = synthetic_order_book("BTC", Decimal("20000"), BOOK_TIME, config=cfg,
                                liquidity_multiplier=Decimal("1"), spread_multiplier="2")
    assert wide.bids[0][0] == Decimal("19998")
    # FTT is much thinner than BTC for the same quote notional
    ftt = synthetic_order_book("FTT", Decimal("22"), BOOK_TIME, config=cfg)
    sell_ftt = estimate_slippage_try(ftt, Decimal("17500000"), quote_price_try=Decimal("35"))
    sell_btc = estimate_slippage_try(normal, Decimal("17500000"), quote_price_try=Decimal("35"))
    assert sell_ftt.slippage_bps > sell_btc.slippage_bps
