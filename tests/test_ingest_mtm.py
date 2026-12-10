"""Offline-deterministic integration and unit tests for Week 2 ingest & MTM valuation."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx
import psycopg
import pytest
import redis

from events.envelope import EventEnvelope
from events.migrations import bootstrap_week2_accounts, ensure_test_database
from events.streams import (
    CG_RISK,
    PX_LAST_KEY,
    STREAM_LEDGER_COMMITTED,
    STREAM_PRICES,
    StreamClient,
)
from ingest.aggregator import aggregate_quotes, summarize_orderbook
from ingest.clients import (
    BinanceClient,
    OkxClient,
    OrderBookDepth,
    PriceQuote,
    PriceSourceError,
    load_cached_prices_csv,
)
from ingest.service import IngestService
from ledger.models import JournalEntrySpec, PostingSpec
from ledger.repository import LedgerRepository
from valuation.models import PricePoint
from valuation.mtm import MarkToMarketEngine
from valuation.service import ValuationService

ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
MTM_TEST_DB_NAME = "demoborsa_risk_test_mtm"
MTM_REDIS_URL = "redis://localhost:6379/2"
REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_PATH = REPO_ROOT / "seed.yaml"
LOCATIONS_PATH = REPO_ROOT / "config" / "locations.yaml"
PRICING_PATH = REPO_ROOT / "config" / "pricing.yaml"

SEED_TIME = datetime(2022, 11, 6, 0, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="session")
def mtm_db_dsn() -> str:
    """Create isolated PostgreSQL database demoborsa_risk_test_mtm once per session."""
    return ensure_test_database(ADMIN_DSN, MTM_TEST_DB_NAME)


@pytest.fixture()
def seeded_mtm_db(mtm_db_dsn: str) -> str:
    """Reset tables and bootstrap Week 2 accounts + seed.yaml in isolated test DB."""
    bootstrap_week2_accounts(mtm_db_dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    with psycopg.connect(mtm_db_dsn) as conn:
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
    bootstrap_week2_accounts(mtm_db_dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    return mtm_db_dsn


@pytest.fixture()
def redis_db2() -> Iterator[redis.Redis]:
    """Provide an isolated flushed Redis DB 2 client."""
    client = redis.Redis.from_url(MTM_REDIS_URL)
    client.flushdb()
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


class _StaticSourceClient:
    """Deterministic offline PriceSourceClient double for IngestService tests."""

    def __init__(
        self,
        source_name: str,
        prices: dict[tuple[str, str], Decimal],
        orderbooks: dict[tuple[str, str], OrderBookDepth] | None = None,
        *,
        event_time: datetime = SEED_TIME,
    ) -> None:
        self.source_name = source_name
        self._prices = prices
        self._orderbooks = orderbooks or {}
        self._event_time = event_time

    def fetch_spot_price(
        self,
        asset: str,
        quote_asset: str = "USDT",
    ) -> PriceQuote | None:
        pair = (asset.upper(), quote_asset.upper())
        if pair not in self._prices:
            raise PriceSourceError(f"{self.source_name} unsupported pair {pair}")
        return PriceQuote(
            source=self.source_name,
            asset=pair[0],
            quote_asset=pair[1],
            price=self._prices[pair],
            event_time=self._event_time,
        )

    def fetch_orderbook(
        self,
        asset: str,
        quote_asset: str = "USDT",
        limit: int = 20,
    ) -> OrderBookDepth | None:
        return self._orderbooks.get((asset.upper(), quote_asset.upper()))


def _feed_baseline_prices(
    engine: MarkToMarketEngine,
    as_of: datetime,
    *,
    overrides: dict[tuple[str, str], Decimal] | None = None,
    seq: int = 1,
) -> None:
    """Feed baseline prices matching seed.yaml reference TRY valuations when USDT/TRY=35."""
    defaults: dict[tuple[str, str], Decimal] = {
        ("BTC", "USDT"): Decimal("100000"),
        ("ETH", "USDT"): Decimal("3000"),
        ("USDC", "USDT"): Decimal("1"),
        ("SOL", "USDT"): Decimal("200"),
        ("FTT", "USDT"): Decimal("20"),
        ("USDT", "TRY"): Decimal("35"),
    }
    if overrides:
        defaults.update(overrides)
    for (asset, quote), price in defaults.items():
        engine.record_price_point(
            PricePoint(
                asset=asset,
                quote_asset=quote,
                price=price,
                event_time=as_of,
                seq=seq,
                source="ingest",
            )
        )


# ---------------------------------------------------------------------------
# 1. Multi-exchange median + outlier filtering, HTTP clients, & CSV archive
# ---------------------------------------------------------------------------


def test_aggregate_three_sources_rejects_rogue_wick_and_computes_exact_decimal_median() -> None:
    t0 = datetime(2022, 11, 8, 12, 0, tzinfo=timezone.utc)
    quotes = [
        PriceQuote("binance", "BTC", "USDT", Decimal("95000.00"), t0),
        PriceQuote("okx", "BTC", "USDT", Decimal("95100.00"), t0),
        PriceQuote("rogue_dex", "BTC", "USDT", Decimal("140000.00"), t0),
    ]
    agg = aggregate_quotes(quotes)

    assert agg.rejected_sources == ["rogue_dex"]
    assert agg.accepted_sources == ["binance", "okx"]
    assert agg.price == Decimal("95050.00")
    assert isinstance(agg.price, Decimal)
    assert agg.single_source is False
    assert agg.spread_warning is False

    # 4 sources with 1 rogue wick -> 3 accepted -> odd median
    quotes_four = quotes + [PriceQuote("kraken", "BTC", "USDT", Decimal("95200.00"), t0)]
    agg_four = aggregate_quotes(quotes_four)
    assert agg_four.rejected_sources == ["rogue_dex"]
    assert agg_four.price == Decimal("95100.00")


def test_aggregate_two_sources_spread_and_single_source() -> None:
    t0 = datetime(2022, 11, 8, 12, 0, tzinfo=timezone.utc)

    # 2 sources within 1% spread -> midpoint
    within_spread = aggregate_quotes(
        [
            PriceQuote("binance", "ETH", "USDT", Decimal("3000"), t0),
            PriceQuote("okx", "ETH", "USDT", Decimal("3015"), t0),
        ]
    )
    assert within_spread.price == Decimal("3007.5")
    assert within_spread.spread_warning is False
    assert within_spread.single_source is False

    # 2 sources > 1% spread without last_trusted_price -> spread_warning=True
    wide_no_ref = aggregate_quotes(
        [
            PriceQuote("binance", "ETH", "USDT", Decimal("3000"), t0),
            PriceQuote("okx", "ETH", "USDT", Decimal("3100"), t0),
        ]
    )
    assert wide_no_ref.spread_warning is True

    # 2 sources > 1% spread WITH last_trusted_price -> picks closest & rejects outlier
    wide_with_ref = aggregate_quotes(
        [
            PriceQuote("binance", "ETH", "USDT", Decimal("3000"), t0),
            PriceQuote("okx", "ETH", "USDT", Decimal("3300"), t0),
        ],
        last_trusted_price=Decimal("3005"),
    )
    assert wide_with_ref.price == Decimal("3000")
    assert wide_with_ref.accepted_sources == ["binance"]
    assert wide_with_ref.rejected_sources == ["okx"]
    assert wide_with_ref.spread_warning is True

    # 1 source -> single_source=True
    single = aggregate_quotes([PriceQuote("binance", "USDT", "TRY", Decimal("35.05"), t0)])
    assert single.price == Decimal("35.05")
    assert single.single_source is True
    assert single.rejected_sources == []


def test_binance_okx_mock_transport_and_orderbook_summary_no_float() -> None:
    t0 = datetime(2022, 11, 8, 12, 0, tzinfo=timezone.utc)

    def binance_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v3/ticker/price":
            return httpx.Response(
                200,
                json={"symbol": "BTCUSDT", "price": "95000.12345678"},
            )
        if request.url.path == "/api/v3/depth":
            return httpx.Response(
                200,
                json={
                    "lastUpdateId": 42,
                    "bids": [["94990.00", "2.0"], ["94980.00", "3.0"]],
                    "asks": [["95010.00", "1.5"], ["95020.00", "2.5"]],
                },
            )
        return httpx.Response(404)

    def okx_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v5/market/ticker":
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "msg": "",
                    "data": [
                        {
                            "instId": "BTC-USDT",
                            "last": "95010.50",
                            "ts": "1667908800000",
                        }
                    ],
                },
            )
        if request.url.path == "/api/v5/market/books":
            return httpx.Response(
                200,
                json={
                    "code": "0",
                    "msg": "",
                    "data": [
                        {
                            "bids": [["95000.00", "1.0", "0", "1"]],
                            "asks": [["95020.00", "1.0", "0", "1"]],
                            "ts": "1667908800000",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    binance = BinanceClient(transport=httpx.MockTransport(binance_handler))
    okx = OkxClient(transport=httpx.MockTransport(okx_handler))
    try:
        q_bin = binance.fetch_spot_price("BTC", "USDT", event_time=t0)
        q_okx = okx.fetch_spot_price("BTC", "USDT")
        assert q_bin.price == Decimal("95000.12345678")
        assert isinstance(q_bin.price, Decimal)
        assert q_okx.price == Decimal("95010.50")
        assert q_okx.event_time == datetime(2022, 11, 8, 12, 0, tzinfo=timezone.utc)

        depth_bin = binance.fetch_orderbook("BTC", "USDT", limit=20, event_time=t0)
        summary = summarize_orderbook(depth_bin)
        assert summary.best_bid == Decimal("94990.00")
        assert summary.best_ask == Decimal("95010.00")
        assert summary.mid == Decimal("95000.00")
        assert summary.spread_bps == (Decimal("20.00") / Decimal("95000.00")) * Decimal("10000")
        assert summary.bid_depth_usdt == Decimal("94990.00") * Decimal("2.0") + Decimal("94980.00") * Decimal("3.0")
        assert summary.ask_depth_usdt == Decimal("95010.00") * Decimal("1.5") + Decimal("95020.00") * Decimal("2.5")

        depth_okx = okx.fetch_orderbook("BTC", "USDT", limit=20)
        assert depth_okx.bids == [(Decimal("95000.00"), Decimal("1.0"))]
        assert depth_okx.asks == [(Decimal("95020.00"), Decimal("1.0"))]
    finally:
        binance.close()
        okx.close()


def test_load_cached_prices_csv_klines_and_trades(tmp_path: Path) -> None:
    # data.binance.vision headerless 1m klines (ms and us timestamps)
    kline_csv = tmp_path / "FTTUSDT-1m-2022-11-08.csv"
    kline_csv.write_text(
        "1667908800000,15.10,15.50,14.80,15.00,1000,1667908859999,15000,50,500,7500,0\n"
        "1667908860000000,15.00,15.20,14.20,14.25,1200,1667908919999999,17100,60,400,5700,0\n",
        encoding="utf-8",
    )
    kline_envs = load_cached_prices_csv(kline_csv, asset="FTT", quote_asset="USDT")
    assert len(kline_envs) == 2
    assert kline_envs[0].event_type == "price_tick"
    assert kline_envs[0].source == "binance_archive"
    assert kline_envs[0].event_time == datetime(2022, 11, 8, 12, 0, tzinfo=timezone.utc)
    assert kline_envs[0].payload["price"] == "15.00"
    assert kline_envs[1].event_time == datetime(2022, 11, 8, 12, 1, tzinfo=timezone.utc)
    assert kline_envs[1].payload["price"] == "14.25"

    # data.binance.vision headerless trades CSV
    trade_csv = tmp_path / "LUNAUSDT-trades-2022-05-11.csv"
    trade_csv.write_text(
        "1001,1.25000000,100.0,125.0,1652227200000,True,True\n"
        "1002,0.85000000,250.0,212.5,1652227260000,False,True\n",
        encoding="utf-8",
    )
    trade_envs = load_cached_prices_csv(trade_csv, asset="LUNA", quote_asset="USDT")
    assert len(trade_envs) == 2
    assert trade_envs[0].payload["asset"] == "LUNA"
    assert trade_envs[0].payload["price"] == "1.25000000"
    assert trade_envs[1].payload["price"] == "0.85000000"


# ---------------------------------------------------------------------------
# 2. IngestService: PG price_ticks idempotency + Redis prices + heartbeat + no TRY
# ---------------------------------------------------------------------------


def test_ingest_service_pg_first_idempotent_redis_publish_and_no_try_conversion(
    seeded_mtm_db: str,
    redis_db2: redis.Redis,
) -> None:
    t0 = datetime(2022, 11, 8, 12, 0, tzinfo=timezone.utc)
    btc_book = OrderBookDepth(
        source="binance",
        asset="BTC",
        quote_asset="USDT",
        event_time=t0,
        bids=[(Decimal("94990"), Decimal("2"))],
        asks=[(Decimal("95010"), Decimal("2"))],
    )

    c_binance = _StaticSourceClient(
        "binance",
        {
            ("BTC", "USDT"): Decimal("95000"),
            ("ETH", "USDT"): Decimal("3000"),
            ("SOL", "USDT"): Decimal("200"),
            ("USDC", "USDT"): Decimal("1"),
            ("FTT", "USDT"): Decimal("20"),
            ("USDT", "TRY"): Decimal("35"),
        },
        orderbooks={("BTC", "USDT"): btc_book},
        event_time=t0,
    )
    c_okx = _StaticSourceClient(
        "okx",
        {
            ("BTC", "USDT"): Decimal("95100"),
            ("ETH", "USDT"): Decimal("3010"),
            ("SOL", "USDT"): Decimal("201"),
            ("USDC", "USDT"): Decimal("1"),
            ("FTT", "USDT"): Decimal("20"),
            # No USDT/TRY on OKX
        },
        event_time=t0,
    )
    c_rogue = _StaticSourceClient(
        "rogue_ex",
        {
            ("BTC", "USDT"): Decimal("150000"),  # outlier!
            ("ETH", "USDT"): Decimal("3005"),
            ("SOL", "USDT"): Decimal("200.5"),
            ("USDC", "USDT"): Decimal("1"),
            ("FTT", "USDT"): Decimal("20"),
        },
        event_time=t0,
    )

    stream_client = StreamClient(redis_client=redis_db2, run_id="live")
    service = IngestService(
        dsn=seeded_mtm_db,
        stream_client=stream_client,
        clients=[c_binance, c_okx, c_rogue],
        pricing_config_path=PRICING_PATH,
        enable_orderbook=True,
    )

    res1 = service.poll_once(event_time=t0)
    assert res1.db_inserted == 6
    assert len(res1.aggregated_prices) == 6
    assert len(res1.orderbook_summaries) == 1

    # Idempotent retry at exact same event_time -> ON CONFLICT DO NOTHING
    res2 = service.poll_once(event_time=t0)
    assert res2.db_inserted == 0

    hb_id = service.publish_heartbeat(t0)
    assert hb_id

    # Verify PostgreSQL price_ticks rows
    with psycopg.connect(seeded_mtm_db) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT asset, quote_asset, price, metadata FROM price_ticks ORDER BY asset, quote_asset"
            )
            rows = cur.fetchall()

    assert len(rows) == 6
    by_pair = {(r[0], r[1]): (Decimal(r[2]), r[3]) for r in rows}
    assert by_pair[("BTC", "USDT")][0] == Decimal("95050")
    assert by_pair[("BTC", "USDT")][1]["rejected_sources"] == ["rogue_ex"]
    assert by_pair[("USDT", "TRY")][0] == Decimal("35")
    # CRITICAL: ingest NEVER computes TRY valuations for crypto assets
    assert all(
        quote == "USDT" or (asset == "USDT" and quote == "TRY")
        for asset, quote in by_pair
    )

    # Verify Redis `prices` stream contains price_tick, orderbook_depth, and heartbeat
    raw_stream = redis_db2.xrange(stream_client.stream_key(STREAM_PRICES))
    envelopes = [EventEnvelope.from_redis_fields(fields) for _, fields in raw_stream]
    event_types = {env.event_type for env in envelopes}
    assert event_types == {"price_tick", "orderbook_depth", "heartbeat"}
    for env in envelopes:
        if env.event_type == "price_tick" and env.payload["asset"] != "USDT":
            assert env.payload["quote_asset"] == "USDT"
            assert "price_try" not in env.payload


# ---------------------------------------------------------------------------
# 3. Flow A test: BTC -5% -> house equity drops 35M->33.25M (77.75M->76.0M), ledger untouched
# ---------------------------------------------------------------------------


def test_flow_a_btc_drop_updates_mtm_without_mutating_ledger(
    seeded_mtm_db: str,
) -> None:
    repo = LedgerRepository(dsn=seeded_mtm_db)
    with psycopg.connect(seeded_mtm_db) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, idempotency_key, entry_type, event_time FROM journal_entries ORDER BY id")
            entries_before = cur.fetchall()
            cur.execute("SELECT id, journal_entry_id, account_id, asset, amount FROM postings ORDER BY id")
            postings_before = cur.fetchall()

    engine = MarkToMarketEngine(pricing_config_path=PRICING_PATH)
    engine.load_from_ledger(seeded_mtm_db)

    t0 = datetime(2022, 11, 6, 12, 0, tzinfo=timezone.utc)
    _feed_baseline_prices(engine, t0, seq=1)
    snap_before = engine.compute_valuation(t0)

    assert snap_before.total_assets_try == Decimal("2120750000.00")
    assert snap_before.customer_liabilities_try == Decimal("2043000000.00")
    assert snap_before.house_equity_try == Decimal("77750000.00")
    assert snap_before.by_asset["BTC"].house_equity_try == Decimal("35000000.00")
    assert (
        snap_before.total_assets_try - snap_before.customer_liabilities_try
        == snap_before.house_equity_try
    )

    # BTC drops 5%: 100,000 -> 95,000 with USDT/TRY = 35
    t1 = t0 + timedelta(seconds=10)
    _feed_baseline_prices(engine, t1, overrides={("BTC", "USDT"): Decimal("95000")}, seq=2)
    snap_after = engine.compute_valuation(t1)

    assert snap_after.by_asset["BTC"].price_try == Decimal("3325000")
    assert snap_after.by_asset["BTC"].house_equity_try == Decimal("33250000.00")
    assert snap_after.house_equity_try == Decimal("76000000.00")
    # Customer 300 BTC drops customer liabilities and assets equally -> zero effect on house equity
    assert snap_after.customer_liabilities_try == Decimal("1990500000.00")
    assert snap_after.total_assets_try == Decimal("2066500000.00")
    assert (
        snap_after.total_assets_try - snap_after.customer_liabilities_try
        == snap_after.house_equity_try
    )

    # Original ledger tables must be 100% untouched!
    with psycopg.connect(seeded_mtm_db) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, idempotency_key, entry_type, event_time FROM journal_entries ORDER BY id")
            entries_after = cur.fetchall()
            cur.execute("SELECT id, journal_entry_id, account_id, asset, amount FROM postings ORDER BY id")
            postings_after = cur.fetchall()

    assert entries_after == entries_before
    assert postings_after == postings_before
    assert repo.get_asset_conservation_sum("BTC") == Decimal("0")


# ---------------------------------------------------------------------------
# 4. USDC depeg test (USDC/USDT = 0.87, never hardcoded to 1 USDT)
# ---------------------------------------------------------------------------


def test_usdc_depeg_uses_market_tick_not_hardcoded_one(
    seeded_mtm_db: str,
) -> None:
    engine = MarkToMarketEngine(pricing_config_path=PRICING_PATH)
    engine.load_from_ledger(seeded_mtm_db)

    t0 = datetime(2023, 3, 11, 14, 0, tzinfo=timezone.utc)
    _feed_baseline_prices(engine, t0, overrides={("USDC", "USDT"): Decimal("0.87")}, seq=1)
    snap = engine.compute_valuation(t0)

    assert snap.by_asset["USDC"].price_try == Decimal("30.45")
    # House holds 100,000 USDC -> 3.50M -> 3.045M (-455,000 TRY)
    assert snap.by_asset["USDC"].house_equity_try == Decimal("3045000.00")
    assert snap.house_equity_try == Decimal("77295000.00")
    assert snap.prices_used["USDC/USDT"].price == Decimal("0.87")


# ---------------------------------------------------------------------------
# 5. USDT/TRY derived fallback & event-time staleness propagation
# ---------------------------------------------------------------------------


def test_usdt_try_derived_fallback_and_staleness_propagation(
    seeded_mtm_db: str,
) -> None:
    engine = MarkToMarketEngine(pricing_config_path=PRICING_PATH)
    engine.load_from_ledger(seeded_mtm_db)

    t0 = datetime(2022, 11, 8, 10, 0, tzinfo=timezone.utc)
    # Feed crypto/USDT without primary USDT/TRY; provide USD/TRY * USDT/USD
    for asset, px in (
        ("BTC", Decimal("100000")),
        ("ETH", Decimal("3000")),
        ("USDC", Decimal("1")),
        ("SOL", Decimal("200")),
        ("FTT", Decimal("20")),
    ):
        engine.record_price_point(PricePoint(asset, "USDT", px, t0, seq=1))

    engine.record_price_point(PricePoint("USD", "TRY", Decimal("35.50"), t0, seq=1, source="fx"))
    engine.record_price_point(PricePoint("USDT", "USD", Decimal("0.998"), t0, seq=2, source="fx"))

    derived_snap = engine.compute_valuation(t0)
    assert "USDT/TRY" in derived_snap.prices_used
    usdt_try_pt = derived_snap.prices_used["USDT/TRY"]
    assert usdt_try_pt.is_derived is True
    assert usdt_try_pt.source == "derived"
    assert usdt_try_pt.price == Decimal("35.4290")
    assert derived_snap.by_asset["USDT"].price_try == Decimal("35.4290")
    assert derived_snap.stale_inputs == set()

    # Now test single-asset staleness (only FTT is stale > 300s)
    engine_stale = MarkToMarketEngine(pricing_config_path=PRICING_PATH)
    engine_stale.load_from_ledger(seeded_mtm_db)
    _feed_baseline_prices(engine_stale, t0, seq=1)

    t_ftt_stale = t0 + timedelta(seconds=310)
    for pair, px in (
        (("BTC", "USDT"), Decimal("100000")),
        (("ETH", "USDT"), Decimal("3000")),
        (("USDC", "USDT"), Decimal("1")),
        (("SOL", "USDT"), Decimal("200")),
        (("USDT", "TRY"), Decimal("35")),
    ):
        engine_stale.record_price_point(PricePoint(pair[0], pair[1], px, t_ftt_stale, seq=2))

    snap_ftt_stale = engine_stale.compute_valuation(t_ftt_stale)
    assert snap_ftt_stale.stale_inputs == {"FTT"}
    assert snap_ftt_stale.by_asset["FTT"].stale is True
    assert snap_ftt_stale.by_asset["FTT"].stale_inputs == {"FTT"}
    assert snap_ftt_stale.by_asset["BTC"].stale is False
    assert snap_ftt_stale.by_asset["TRY"].stale is False

    # Now test USDT/TRY staleness propagation (> 120s): ALL non-TRY assets become stale
    t_fx_stale = t_ftt_stale + timedelta(seconds=130)
    for pair, px in (
        (("BTC", "USDT"), Decimal("100000")),
        (("ETH", "USDT"), Decimal("3000")),
        (("USDC", "USDT"), Decimal("1")),
        (("SOL", "USDT"), Decimal("200")),
        (("FTT", "USDT"), Decimal("20")),
    ):
        engine_stale.record_price_point(PricePoint(pair[0], pair[1], px, t_fx_stale, seq=3))

    snap_fx_stale = engine_stale.compute_valuation(t_fx_stale)
    assert snap_fx_stale.stale_inputs == {"USDT/TRY"}
    for non_try in ("BTC", "ETH", "USDT", "USDC", "SOL", "FTT"):
        assert snap_fx_stale.by_asset[non_try].stale is True
        assert "USDT/TRY" in snap_fx_stale.by_asset[non_try].stale_inputs
    assert snap_fx_stale.by_asset["TRY"].stale is False


# ---------------------------------------------------------------------------
# 6. Dual-clock gating + batch_seq idempotency + gap recovery + reconcile + px:last
# ---------------------------------------------------------------------------


def test_dual_clock_gating_idempotency_gap_recovery_reconcile_and_px_last(
    seeded_mtm_db: str,
    redis_db2: redis.Redis,
) -> None:
    run_id = "ftx-replay-1"
    stream_client = StreamClient(redis_client=redis_db2, run_id=run_id)
    service = ValuationService(
        stream_client=stream_client,
        dsn=seeded_mtm_db,
        pricing_config_path=PRICING_PATH,
    )
    service.initialize()

    e1 = datetime(2022, 11, 8, 12, 1, tzinfo=timezone.utc)
    e2 = datetime(2022, 11, 8, 12, 2, tzinfo=timezone.utc)
    e3 = datetime(2022, 11, 8, 12, 3, tzinfo=timezone.utc)

    # Publish price ticks for E1 (including duplicate event_time tie-break by seq) + future tick at E2
    baseline = {
        "BTC": "95000",
        "ETH": "3000",
        "USDC": "1",
        "SOL": "200",
        "FTT": "15",
    }
    seq = 1
    for asset, px in baseline.items():
        stream_client.publish(
            STREAM_PRICES,
            EventEnvelope(
                event_id=f"px-{asset}-1",
                event_type="price_tick",
                event_time=e1,
                source="sim",
                seq=seq,
                run_id=run_id,
                payload={"asset": asset, "quote_asset": "USDT", "price": px},
            ),
        )
        seq += 1

    # Tie-break check: higher seq at E1 overrides lower seq for BTC; E2 tick must NOT leak into E1
    stream_client.publish(
        STREAM_PRICES,
        EventEnvelope(
            event_id="px-BTC-tie",
            event_type="price_tick",
            event_time=e1,
            source="sim",
            seq=seq + 10,
            run_id=run_id,
            payload={"asset": "BTC", "quote_asset": "USDT", "price": "96000"},
        ),
    )
    stream_client.publish(
        STREAM_PRICES,
        EventEnvelope(
            event_id="px-BTC-future",
            event_type="price_tick",
            event_time=e2,
            source="sim",
            seq=seq + 11,
            run_id=run_id,
            payload={"asset": "BTC", "quote_asset": "USDT", "price": "80000"},
        ),
    )
    stream_client.publish(
        STREAM_PRICES,
        EventEnvelope(
            event_id="px-USDTTRY-1",
            event_type="price_tick",
            event_time=e1,
            source="sim",
            seq=seq + 12,
            run_id=run_id,
            payload={"asset": "USDT", "quote_asset": "TRY", "price": "35"},
        ),
    )
    stream_client.publish(
        STREAM_PRICES,
        EventEnvelope(
            event_id="epoch-e1",
            event_type="epoch_end",
            event_time=e1,
            source="sim",
            seq=seq + 13,
            run_id=run_id,
            payload={"barrier_time": e1.isoformat()},
        ),
    )

    # Only prices arrived -> dual-clock gating blocks evaluation because ledger_watermark < E1
    snaps_before_lc = service.process_once()
    assert snaps_before_lc == []

    # Verify Redis px:last is updated even in replay mode under scoped key {run_id}:px:last
    px_key = stream_client.stream_key(PX_LAST_KEY)
    assert px_key == f"{run_id}:px:last"
    px_last = service.get_px_last()
    assert json.loads(redis_db2.hget(px_key, "BTC/USDT"))["price"] == "80000"
    assert px_last["USDT/TRY"]["price"] == "35"
    assert px_last["ETH/USDT"]["price_try"] == "105000"

    # Now commit withdrawal in ledger and publish ledger_committed(batch_seq=1, watermark=E1)
    repo = LedgerRepository(dsn=seeded_mtm_db)
    entry_w1 = repo.record_entry(
        JournalEntrySpec(
            idempotency_key="sim:w-e1",
            entry_type="withdrawal",
            event_time=e1,
            postings=[
                PostingSpec("assets:hot_wallet", "BTC", Decimal("-0.5")),
                PostingSpec("liabilities:customer_pool", "BTC", Decimal("0.5")),
            ],
        )
    )
    batch1_payload = {
        "batch_seq": 1,
        "prev_watermark": SEED_TIME.isoformat(),
        "watermark": e1.isoformat(),
        "max_entry_id": entry_w1.entry_id,
        "deltas": [
            {"account": "assets:hot_wallet", "asset": "BTC", "amount": "-0.5"},
            {"account": "liabilities:customer_pool", "asset": "BTC", "amount": "0.5"},
        ],
    }
    stream_client.publish(
        STREAM_LEDGER_COMMITTED,
        EventEnvelope(
            event_id="lc-1",
            event_type="ledger_committed",
            event_time=e1,
            source="ledger-writer",
            seq=1,
            run_id=run_id,
            payload=batch1_payload,
        ),
    )

    snaps_after_lc = service.process_once()
    assert len(snaps_after_lc) == 1
    snap_e1 = snaps_after_lc[0]
    assert snap_e1.as_of == e1
    # E1 must use seq-tie-broken 96000 (NOT 95000 and NOT future E2 80000!)
    assert snap_e1.prices_used["BTC/USDT"].price == Decimal("96000")
    assert snap_e1.by_asset["BTC"].assets_qty == Decimal("309.5")
    assert snap_e1.by_asset["BTC"].liabilities_qty == Decimal("299.5")
    assert snap_e1.by_asset["BTC"].house_equity_qty == Decimal("10")

    # Verify XACK cleared pending entries on both streams
    assert redis_db2.xpending(stream_client.stream_key(STREAM_PRICES), CG_RISK)["pending"] == 0
    assert (
        redis_db2.xpending(stream_client.stream_key(STREAM_LEDGER_COMMITTED), CG_RISK)["pending"]
        == 0
    )

    # Idempotency: re-applying batch_seq=1 returns False and does not double-subtract
    assert service.engine.apply_ledger_committed(batch1_payload, dsn=seeded_mtm_db) is False
    assert service.engine.reconcile_with_ledger(seeded_mtm_db) is True

    # Gap recovery: write batch 2 directly in PG, skip batch_seq=2 message, send batch_seq=3
    entry_w2 = repo.record_entry(
        JournalEntrySpec(
            idempotency_key="sim:w-e2-missed",
            entry_type="withdrawal",
            event_time=e2,
            postings=[
                PostingSpec("assets:hot_wallet", "BTC", Decimal("-1.5")),
                PostingSpec("liabilities:customer_pool", "BTC", Decimal("1.5")),
            ],
        )
    )
    entry_w3 = repo.record_entry(
        JournalEntrySpec(
            idempotency_key="sim:w-e3",
            entry_type="withdrawal",
            event_time=e3,
            postings=[
                PostingSpec("assets:hot_wallet", "ETH", Decimal("-10")),
                PostingSpec("liabilities:customer_pool", "ETH", Decimal("10")),
            ],
        )
    )
    batch3_payload = {
        "batch_seq": 3,
        "prev_watermark": e2.isoformat(),
        "watermark": e3.isoformat(),
        "max_entry_id": entry_w3.entry_id,
        "deltas": [
            {"account": "assets:hot_wallet", "asset": "ETH", "amount": "-10"},
            {"account": "liabilities:customer_pool", "asset": "ETH", "amount": "10"},
        ],
    }
    assert service.engine.apply_ledger_committed(batch3_payload, dsn=seeded_mtm_db) is True
    assert service.engine.reconcile_with_ledger(seeded_mtm_db) is True
    balances = {(b.account_code, b.asset): b.signed_balance for b in service.engine.get_account_balances()}
    assert balances[("assets:hot_wallet", "BTC")] == Decimal("23.0")
    assert balances[("assets:hot_wallet", "ETH")] == Decimal("190")
    assert entry_w2.entry_id < entry_w3.entry_id

    # Reconcile mismatch detection & rebuild from PG
    repo.record_entry(
        JournalEntrySpec(
            idempotency_key="sim:direct-pg-unannounced",
            entry_type="deposit",
            event_time=e3 + timedelta(seconds=5),
            postings=[
                PostingSpec("assets:hot_wallet", "BTC", Decimal("2")),
                PostingSpec("liabilities:customer_pool", "BTC", Decimal("-2")),
            ],
        )
    )
    assert service.engine.reconcile_with_ledger(seeded_mtm_db) is False
    assert service.engine.reconcile_with_ledger(seeded_mtm_db) is True


# ---------------------------------------------------------------------------
# 7. by_counterparty grouping: assets:offshore_ftx + assets:in_transit:offshore_ftx
# ---------------------------------------------------------------------------


def test_by_counterparty_aggregates_in_transit_under_risk_owner(
    seeded_mtm_db: str,
) -> None:
    repo = LedgerRepository(dsn=seeded_mtm_db)
    t_transfer = datetime(2022, 11, 8, 13, 0, tzinfo=timezone.utc)
    repo.record_entry(
        JournalEntrySpec(
            idempotency_key="sim:t-ftx-01.initiated",
            entry_type="transfer_initiated",
            event_time=t_transfer,
            postings=[
                PostingSpec("assets:offshore_ftx", "USDT", Decimal("-3000000")),
                PostingSpec("assets:in_transit:offshore_ftx", "USDT", Decimal("3000000")),
            ],
        )
    )

    engine = MarkToMarketEngine(pricing_config_path=PRICING_PATH)
    engine.load_from_ledger(seeded_mtm_db)
    _feed_baseline_prices(engine, t_transfer)

    snap = engine.compute_valuation(t_transfer)
    # 2M USDT + 25k FTT at offshore_ftx = 87.50M TRY; 3M USDT in transit = 105.00M TRY
    assert snap.by_location["assets:offshore_ftx"] == Decimal("87500000.00")
    assert snap.by_location["assets:in_transit:offshore_ftx"] == Decimal("105000000.00")
    # Grouped by COALESCE(counterparty_ref, code) -> unchanged 192.50M TRY under assets:offshore_ftx
    assert snap.by_counterparty["assets:offshore_ftx"] == Decimal("192500000.00")
    # Self-custody accounts are NOT counterparties
    assert "assets:cold_wallet" not in snap.by_counterparty
    assert "assets:hot_wallet" not in snap.by_counterparty


# ---------------------------------------------------------------------------
# 8. Zero-float guard check
# ---------------------------------------------------------------------------


def test_zero_float_invariant_across_ingest_and_valuation() -> None:
    t0 = datetime(2022, 11, 8, 12, 0, tzinfo=timezone.utc)

    with pytest.raises(ValueError, match="float"):
        PriceQuote("binance", "BTC", "USDT", 95000.5, t0)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="float"):
        OrderBookDepth(
            "binance",
            "BTC",
            "USDT",
            t0,
            bids=[(95000.0, Decimal("1"))],  # type: ignore[list-item]
            asks=[(Decimal("95010"), Decimal("1"))],
        )

    with pytest.raises(ValueError, match="float"):
        PricePoint("BTC", "USDT", 95000.5, t0)  # type: ignore[arg-type]


def test_live_ingest_to_valuation_px_last_and_pg_price_recovery(
    seeded_mtm_db: str,
    redis_db2: redis.Redis,
) -> None:
    t0 = datetime(2022, 11, 8, 15, 0, tzinfo=timezone.utc)
    stream_client = StreamClient(redis_client=redis_db2, run_id="live")

    c_binance = _StaticSourceClient(
        "binance",
        {
            ("BTC", "USDT"): Decimal("95000"),
            ("ETH", "USDT"): Decimal("3000"),
            ("SOL", "USDT"): Decimal("200"),
            ("USDC", "USDT"): Decimal("0.999"),
            ("FTT", "USDT"): Decimal("18"),
            ("USDT", "TRY"): Decimal("35"),
        },
        event_time=t0,
    )
    ingest_svc = IngestService(
        dsn=seeded_mtm_db,
        stream_client=stream_client,
        clients=[c_binance],
        pricing_config_path=PRICING_PATH,
    )
    val_svc = ValuationService(
        stream_client=stream_client,
        dsn=seeded_mtm_db,
        pricing_config_path=PRICING_PATH,
    )
    val_svc.initialize()

    # Reverse dual-clock arrival: ledger_committed arrives BEFORE prices/heartbeat
    stream_client.publish(
        STREAM_LEDGER_COMMITTED,
        EventEnvelope(
            event_id="live-lc-1",
            event_type="ledger_committed",
            event_time=t0,
            source="ledger-writer",
            seq=1,
            run_id="live",
            payload={
                "batch_seq": 1,
                "prev_watermark": SEED_TIME.isoformat(),
                "watermark": t0.isoformat(),
                "deltas": [],
            },
        ),
    )
    assert val_svc.process_once() == []  # price_barrier not >= t0 yet!

    # Now ingest polls prices and emits heartbeat barrier
    ingest_svc.poll_once(event_time=t0)
    ingest_svc.publish_heartbeat(t0)

    snaps = val_svc.process_once()
    assert len(snaps) == 1
    assert snaps[0].as_of == t0
    assert snaps[0].by_asset["BTC"].price_try == Decimal("3325000")

    # Live mode writes unprefixed Redis hash key "px:last"
    assert stream_client.stream_key(PX_LAST_KEY) == "px:last"
    px_last = val_svc.get_px_last()
    assert px_last["BTC/USDT"]["price"] == "95000"
    assert px_last["BTC/USDT"]["price_try"] == "3325000"
    assert px_last["USDT/TRY"]["price"] == "35"

    # Simulate Redis wipe and recover prices + balances from PostgreSQL
    redis_db2.flushdb()
    recovered_engine = MarkToMarketEngine(pricing_config_path=PRICING_PATH)
    recovered_engine.load_from_ledger(seeded_mtm_db)
    loaded_ticks = recovered_engine.load_prices_from_db(seeded_mtm_db)
    assert loaded_ticks == 6
    recovered_snap = recovered_engine.compute_valuation(t0)
    assert recovered_snap.by_asset["BTC"].price_try == Decimal("3325000")
    assert recovered_snap.by_asset["USDC"].price_try == Decimal("34.965")

