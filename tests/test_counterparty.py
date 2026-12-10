"""Counterparty exposure & concentration (Hafta 5, FR-5.3; SYSTEM_DESIGN §2.4, RFC §5 note).

Isolation: PostgreSQL `demoborsa_risk_test_counterparty` (no Redis).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from events.migrations import bootstrap_week2_accounts, ensure_test_database
from risk.counterparty import CounterpartyProvider, compute_counterparty_exposure, hhi
from risk.engine import MetricContext, PriceHistoryBuffer, default_providers
from risk.market_models import MarketRiskConfig
from risk.store import apply_week4_migrations
from valuation.models import PricePoint
from valuation.mtm import MarkToMarketEngine

ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
CP_DB_NAME = "demoborsa_risk_test_counterparty"
REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_PATH = REPO_ROOT / "seed.yaml"
LOCATIONS_PATH = REPO_ROOT / "config" / "locations.yaml"
SEED_TIME = datetime(2022, 11, 6, 0, 0, tzinfo=timezone.utc)
T = SEED_TIME + timedelta(minutes=1)

SEED_USDT = {"BTC": "100000", "ETH": "3000", "USDC": "1", "SOL": "200", "FTT": "20"}
M = Decimal("1000000")


@pytest.fixture(scope="module")
def cp_dsn() -> str:
    dsn = ensure_test_database(ADMIN_DSN, CP_DB_NAME)
    apply_week4_migrations(dsn)
    bootstrap_week2_accounts(dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    with psycopg.connect(dsn) as conn:
        conn.execute(
            """
            TRUNCATE TABLE metric_snapshots, price_snapshots, price_ticks, ledger_watermarks,
                internal_transfers, postings, journal_entries, accounts
            RESTART IDENTITY CASCADE
            """
        )
    bootstrap_week2_accounts(dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    return dsn


def _engine(dsn: str, *, at: datetime = T, stale_ftt: bool = False) -> MarkToMarketEngine:
    eng = MarkToMarketEngine()
    eng.load_from_ledger(dsn)
    for asset, px in SEED_USDT.items():
        t = at - timedelta(days=1) if (stale_ftt and asset == "FTT") else at
        eng.record_price_point(PricePoint(asset, "USDT", Decimal(px), t, seq=1, source="test"))
    eng.record_price_point(PricePoint("USDT", "TRY", Decimal("35"), at, seq=1, source="test"))
    return eng


def _move_to_in_transit(eng: MarkToMarketEngine, source: str, in_transit: str,
                        asset: str, qty: Decimal) -> None:
    """Simulate `transfer_initiated` (S -> in_transit:<ref>) directly on the MTM balances."""
    eng._balances[(source, asset)] -= qty  # noqa: SLF001 - test helper
    eng._balances[(in_transit, asset)] = eng._balances.get((in_transit, asset), Decimal(0)) + qty  # noqa: SLF001


def test_seed_counterparty_exposure_ftx_is_2_48x_equity(cp_dsn: str) -> None:
    eng = _engine(cp_dsn)
    snap = eng.compute_valuation(T)
    rep = compute_counterparty_exposure(eng.get_account_balances(), snap)

    assert snap.total_assets_try == Decimal("2120750000")
    assert snap.house_equity_try == Decimal("77750000")
    exp = {k: v.exposure_try for k, v in rep.counterparties.items()}
    assert exp == {
        "assets:custody_1": Decimal("178.5") * M,
        "assets:mm_1": Decimal("105") * M,
        "assets:mm_2": Decimal("57.75") * M,
        "assets:offshore_ftx": Decimal("192.5") * M,
        "assets:tr_bank_a": Decimal("190") * M,
        "assets:tr_bank_b": Decimal("130") * M,
    }
    # cross-check with the valuation layer's own COALESCE(counterparty_ref, code) grouping
    assert exp == {k: v for k, v in snap.by_counterparty.items() if v}
    assert rep.total_counterparty_exposure_try == Decimal("853.75") * M

    ftx = rep.counterparties["assets:offshore_ftx"]
    assert ftx.category == "offshore_exchange"
    assert ftx.by_asset == {"USDT": Decimal("175") * M, "FTT": Decimal("17.5") * M}
    assert ftx.exposure_to_equity.quantize(Decimal("0.01")) == Decimal("2.48")
    assert ftx.share_of_total_assets.quantize(Decimal("0.0001")) == Decimal("0.0908")
    assert rep.max_exposure_counterparty == "assets:offshore_ftx"
    assert rep.max_exposure_try == Decimal("192.5") * M
    assert rep.max_exposure_to_equity == Decimal("192.5") / Decimal("77.75")
    assert rep.max_share_of_total_assets == Decimal("192.5") / Decimal("2120.75")

    # HHI over counterparty exposure shares and over all locations
    shares = [Decimal(x) / Decimal("853.75") for x in ("192.5", "190", "178.5", "130", "105", "57.75")]
    assert abs(rep.hhi - sum((s * s for s in shares), Decimal(0))) < Decimal("1e-24")
    assert rep.hhi.quantize(Decimal("0.0001")) == Decimal("0.1870")
    assert rep.hhi_all_locations.quantize(Decimal("0.0001")) == Decimal("0.2759")

    d = rep.to_dict()
    assert set(d["by_category"]) == {
        "bank", "market_maker", "offshore_exchange", "qualified_custodian"
    }
    assert Decimal(d["by_category"]["bank"]["exposure_try"]) == Decimal("320") * M
    assert d["by_category"]["bank"]["counterparties"] == ["assets:tr_bank_a", "assets:tr_bank_b"]
    assert Decimal(d["by_category"]["market_maker"]["exposure_try"]) == Decimal("162.75") * M
    assert Decimal(d["hhi_points"]).quantize(Decimal("1")) == Decimal("1870")
    assert d["stale"] is False and d["stale_inputs"] == []
    assert d["equity_non_positive"] is False
    # Decimal-only payload: no float anywhere
    assert all(not isinstance(v, float) for v in d.values())


def test_in_transit_is_attributed_to_risk_owner(cp_dsn: str) -> None:
    """Akış C: offshore_ftx -> hot_wallet 3M USDT in transit; FTX exposure unchanged."""
    eng = _engine(cp_dsn)
    _move_to_in_transit(eng, "assets:offshore_ftx", "assets:in_transit:offshore_ftx",
                        "USDT", Decimal("3000000"))
    # own cold -> hot in transit is never a counterparty
    _move_to_in_transit(eng, "assets:cold_wallet", "assets:in_transit:self", "BTC", Decimal("1"))
    snap = eng.compute_valuation(T)
    rep = compute_counterparty_exposure(eng.get_account_balances(), snap)
    ftx = rep.counterparties["assets:offshore_ftx"]
    assert ftx.exposure_try == Decimal("192.5") * M
    assert ftx.in_transit_try == Decimal("105") * M
    assert ftx.by_location == {
        "assets:in_transit:offshore_ftx": Decimal("105") * M,
        "assets:offshore_ftx": Decimal("87.5") * M,
    }
    assert "assets:in_transit:self" not in rep.counterparties
    assert ftx.exposure_to_equity.quantize(Decimal("0.01")) == Decimal("2.48")


def test_owner_with_only_in_transit_balance_keeps_category(cp_dsn: str) -> None:
    eng = _engine(cp_dsn)
    _move_to_in_transit(eng, "assets:mm_2", "assets:in_transit:mm_2", "ETH", Decimal("150"))
    _move_to_in_transit(eng, "assets:mm_2", "assets:in_transit:mm_2", "USDT", Decimal("1200000"))
    snap = eng.compute_valuation(T)
    provider = CounterpartyProvider()
    ctx = MetricContext(
        as_of=T, run_id="t", snapshot=snap, mtm=eng,
        price_history=PriceHistoryBuffer(60, 30), market_config=MarketRiskConfig(),
        is_hourly=False,
    )
    meta = eng.account_meta()
    assert meta["assets:mm_2"].category == "market_maker"
    meta.clear()  # a copy: the engine's chart of accounts is untouched
    assert eng.account_meta()
    out = provider.compute(ctx)
    mm2 = out.payload["counterparties"]["assets:mm_2"]
    assert mm2["category"] == "market_maker"
    assert Decimal(mm2["exposure_try"]) == Decimal("57.75") * M
    assert mm2["in_transit_try"] == mm2["exposure_try"]


def test_stale_propagation(cp_dsn: str) -> None:
    eng = _engine(cp_dsn, stale_ftt=True)
    snap = eng.compute_valuation(T)
    rep = compute_counterparty_exposure(eng.get_account_balances(), snap)
    assert "FTT" in rep.stale_inputs
    assert rep.counterparties["assets:offshore_ftx"].stale_inputs == frozenset({"FTT"})
    assert rep.counterparties["assets:tr_bank_a"].stale_inputs == frozenset()
    d = rep.to_dict()
    assert d["stale"] is True
    assert d["counterparties"]["assets:offshore_ftx"]["stale"] is True


def test_deterministic_and_negative_equity(cp_dsn: str) -> None:
    eng = _engine(cp_dsn)
    snap = eng.compute_valuation(T)
    a = compute_counterparty_exposure(eng.get_account_balances(), snap).to_dict()
    b = compute_counterparty_exposure(list(reversed(eng.get_account_balances())), snap).to_dict()
    assert a == b

    # house equity wiped out: ratios undefined (limit-engine treats ratio as worst)
    eng._balances[("equity:house_inventory", "TRY")] += Decimal("200000000")  # noqa: SLF001
    eng._balances[("liabilities:customer_pool", "TRY")] -= Decimal("200000000")  # noqa: SLF001
    snap2 = eng.compute_valuation(T)
    assert snap2.house_equity_try < 0
    d = compute_counterparty_exposure(eng.get_account_balances(), snap2).to_dict()
    assert d["equity_non_positive"] is True
    assert d["max_exposure_to_equity"] is None
    assert d["counterparties"]["assets:offshore_ftx"]["exposure_to_equity"] is None


def test_hhi_helper_and_default_provider_registration() -> None:
    assert hhi([]) is None
    assert hhi([Decimal("5")]) == Decimal("1")
    assert hhi([Decimal("1"), Decimal("1")]) == Decimal("0.5")
    assert hhi([Decimal("1"), Decimal("0"), Decimal("-3")]) == Decimal("1")
    p = [x for x in default_providers(dsn=None) if x.name == "counterparty"]
    assert len(p) == 1 and p[0].schedule == "epoch"
