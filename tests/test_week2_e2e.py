"""End-to-end Week 2 integration tests across Ingest, LedgerWriter, and ValuationService.

Isolation: PostgreSQL `demoborsa_risk_test_e2e` and Redis `redis://localhost:6379/3`.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
import redis

from events.envelope import EventEnvelope
from events.migrations import bootstrap_week2_accounts, ensure_test_database
from events.streams import (
    STREAM_LEDGER_COMMITTED,
    STREAM_PRICES,
    STREAM_TRADES,
    STREAM_TRANSFERS,
    StreamClient,
)
from ingest.clients import OrderBookDepth, PriceQuote, PriceSourceError
from ingest.service import IngestService
from ledger.repository import LedgerRepository
from ledger.writer import LedgerWriter
from valuation.service import ValuationService

ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
E2E_DB_NAME = "demoborsa_risk_test_e2e"
E2E_REDIS_URL = "redis://localhost:6379/3"

REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_PATH = REPO_ROOT / "seed.yaml"
LOCATIONS_PATH = REPO_ROOT / "config" / "locations.yaml"
PRICING_PATH = REPO_ROOT / "config" / "pricing.yaml"

ALL_ASSETS = ("BTC", "ETH", "USDT", "USDC", "SOL", "FTT", "TRY")
UTC = timezone.utc
E1 = datetime(2022, 11, 7, 10, 1, 0, tzinfo=UTC)
E2 = datetime(2022, 11, 7, 10, 2, 0, tzinfo=UTC)


class _ConfigurablePriceClient:
    """Deterministic offline PriceSourceClient with mutable pair prices."""

    def __init__(self, source_name: str, prices: dict[tuple[str, str], Decimal]) -> None:
        self.source_name = source_name
        self.prices = dict(prices)
        self.event_time = E1

    def fetch_spot_price(self, asset: str, quote_asset: str = "USDT") -> PriceQuote | None:
        pair = (asset.upper(), quote_asset.upper())
        if pair not in self.prices:
            raise PriceSourceError(f"{self.source_name}: missing {pair}")
        return PriceQuote(
            source=self.source_name,
            asset=pair[0],
            quote_asset=pair[1],
            price=self.prices[pair],
            event_time=self.event_time,
        )

    def fetch_orderbook(
        self, asset: str, quote_asset: str = "USDT", limit: int = 20
    ) -> OrderBookDepth | None:
        return None


@pytest.fixture(scope="session")
def e2e_db_dsn() -> str:
    return ensure_test_database(ADMIN_DSN, E2E_DB_NAME)


@pytest.fixture()
def seeded_e2e_dsn(e2e_db_dsn: str) -> str:
    bootstrap_week2_accounts(e2e_db_dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    with psycopg.connect(e2e_db_dsn) as conn:
        conn.execute(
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
    bootstrap_week2_accounts(e2e_db_dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    return e2e_db_dsn


@pytest.fixture()
def redis_db3() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(E2E_REDIS_URL)
    client.flushdb()
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


def _make_envelope(
    event_type: str,
    event_id: str,
    event_time: datetime,
    payload: dict[str, object],
    *,
    correlation_id: str | None = None,
    source: str = "sim",
    run_id: str = "live",
) -> EventEnvelope:
    return EventEnvelope(
        event_id=event_id,
        event_type=event_type,
        event_time=event_time,
        source=source,
        correlation_id=correlation_id,
        run_id=run_id,
        emitted_at=event_time,
        payload=dict(payload),
    )


def _db_entry_and_posting_counts(dsn: str) -> tuple[int, int]:
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM journal_entries")
            entries = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM postings")
            postings = int(cur.fetchone()[0])
    return entries, postings


def test_week2_end_to_end_streaming_pipeline_and_restart_idempotency(
    seeded_e2e_dsn: str,
    redis_db3: redis.Redis,
) -> None:
    stream_client = StreamClient(redis_db3, run_id="live")
    writer = LedgerWriter(seeded_e2e_dsn, redis_db3, consumer_name="e2e-writer")
    valuation_svc = ValuationService(
        stream_client=stream_client,
        dsn=seeded_e2e_dsn,
        pricing_config_path=PRICING_PATH,
        consumer_name="e2e-val-1",
    )
    valuation_svc.initialize()

    base_prices = {
        ("BTC", "USDT"): Decimal("100000"),
        ("ETH", "USDT"): Decimal("3000"),
        ("SOL", "USDT"): Decimal("200"),
        ("FTT", "USDT"): Decimal("20"),
        ("USDC", "USDT"): Decimal("1"),
        ("USDT", "TRY"): Decimal("35"),
    }
    rogue_prices = {
        ("BTC", "USDT"): Decimal("120000"),   # +20% outlier -> rejected
        ("ETH", "USDT"): Decimal("3600"),     # +20% outlier -> rejected
        ("SOL", "USDT"): Decimal("240"),      # +20% outlier -> rejected
        ("FTT", "USDT"): Decimal("24"),       # +20% outlier -> rejected
        ("USDC", "USDT"): Decimal("1.20"),    # +20% outlier -> rejected
        ("USDT", "TRY"): Decimal("42"),       # +20% outlier -> rejected
    }
    binance_mock = _ConfigurablePriceClient("binance", base_prices)
    okx_mock = _ConfigurablePriceClient("okx", base_prices)
    rogue_mock = _ConfigurablePriceClient("rogue", rogue_prices)

    ingest_svc = IngestService(
        dsn=seeded_e2e_dsn,
        stream_client=stream_client,
        clients=[binance_mock, okx_mock, rogue_mock],
        pricing_config_path=PRICING_PATH,
    )

    try:
        # ------------------------------------------------------------------
        # Epoch 1: Ledger events + baseline multi-source prices -> Valuation
        # ------------------------------------------------------------------
        t1_tx = datetime(2022, 11, 7, 10, 0, 30, tzinfo=UTC)
        t1_trade = datetime(2022, 11, 7, 10, 0, 40, tzinfo=UTC)

        stream_client.publish(
            STREAM_TRANSFERS,
            _make_envelope(
                "withdrawal",
                "e2e-w-1",
                t1_tx,
                {"account": "assets:hot_wallet", "asset": "BTC", "amount": "0.5"},
            ),
        )
        stream_client.publish(
            STREAM_TRANSFERS,
            _make_envelope(
                "transfer_initiated",
                "t-ftx-01.initiated",
                t1_tx,
                {
                    "source_account": "assets:offshore_ftx",
                    "dest_account": "assets:hot_wallet",
                    "asset": "USDT",
                    "amount": "3000000",
                },
                correlation_id="t-ftx-01",
            ),
        )
        stream_client.publish(
            STREAM_TRANSFERS,
            _make_envelope("epoch_end", "tr-e1", E1, {"epoch": E1.isoformat()}),
        )

        stream_client.publish(
            STREAM_TRADES,
            _make_envelope(
                "house_trade",
                "e2e-ht-1",
                t1_trade,
                {
                    "venue": "assets:mm_1",
                    "side": "sell",
                    "base_asset": "BTC",
                    "quote_asset": "USDT",
                    "base_amount": "1",
                    "quote_amount": "100000",
                },
            ),
        )
        stream_client.publish(
            STREAM_TRADES,
            _make_envelope("epoch_end", "td-e1", E1, {"epoch": E1.isoformat()}),
        )

        writer_reports = writer.process_available()
        assert sum(r.committed for r in writer_reports) == 3
        assert writer.committed_watermark == E1

        binance_mock.event_time = E1
        okx_mock.event_time = E1
        rogue_mock.event_time = E1
        poll1 = ingest_svc.poll_once(E1)
        assert len(poll1.aggregated_prices) == 6
        for agg in poll1.aggregated_prices:
            assert agg.rejected_sources == ["rogue"]
            assert agg.price == base_prices[(agg.asset, agg.quote_asset)]
        ingest_svc.publish_epoch_end(E1)

        snaps1 = valuation_svc.process_once()
        assert len(snaps1) == 1
        snap1 = snaps1[0]
        assert snap1.as_of == E1
        assert snap1.total_assets_try - snap1.customer_liabilities_try == snap1.house_equity_try
        # House sold 1 BTC (3.5M TRY) for 100k USDT (3.5M TRY) -> equity stays 77.75M TRY
        assert snap1.house_equity_try == Decimal("77750000")
        # 3M USDT moved to assets:in_transit:offshore_ftx -> FTX counterparty stays 192.5M TRY
        assert snap1.by_counterparty["assets:offshore_ftx"] == Decimal("192500000")
        assert snap1.by_location["assets:in_transit:offshore_ftx"] == Decimal("105000000")

        px_last_1 = valuation_svc.get_px_last()
        assert {
            "BTC/USDT",
            "ETH/USDT",
            "SOL/USDT",
            "USDC/USDT",
            "FTT/USDT",
            "USDT/TRY",
        } <= set(px_last_1)
        assert valuation_svc.engine.reconcile_with_ledger(seeded_e2e_dsn) is True

        # Snapshot DB row/balance counts before Epoch 2 price shock
        counts_e1 = _db_entry_and_posting_counts(seeded_e2e_dsn)
        repo = LedgerRepository(dsn=seeded_e2e_dsn)
        balances_e1 = repo.get_balances()

        # ------------------------------------------------------------------
        # Epoch 2: BTC -5% drop & USDC depeg (0.87); ledger stays untouched
        # ------------------------------------------------------------------
        stream_client.publish(
            STREAM_TRANSFERS,
            _make_envelope("epoch_end", "tr-e2", E2, {"epoch": E2.isoformat()}),
        )
        stream_client.publish(
            STREAM_TRADES,
            _make_envelope("epoch_end", "td-e2", E2, {"epoch": E2.isoformat()}),
        )
        writer_reports_2 = writer.process_available()
        assert sum(r.committed for r in writer_reports_2) == 0
        assert writer.committed_watermark == E2

        binance_mock.prices[("BTC", "USDT")] = Decimal("95000")
        okx_mock.prices[("BTC", "USDT")] = Decimal("95000")
        binance_mock.prices[("USDC", "USDT")] = Decimal("0.87")
        okx_mock.prices[("USDC", "USDT")] = Decimal("0.87")
        binance_mock.event_time = E2
        okx_mock.event_time = E2
        rogue_mock.event_time = E2

        poll2 = ingest_svc.poll_once(E2)
        assert all(agg.rejected_sources == ["rogue"] for agg in poll2.aggregated_prices)
        ingest_svc.publish_epoch_end(E2)

        snaps2 = valuation_svc.process_once()
        assert len(snaps2) == 1
        snap2 = snaps2[0]
        assert snap2.as_of == E2

        # Ledger invariance: rows, balances, and zero-sum conservation untouched by prices
        assert _db_entry_and_posting_counts(seeded_e2e_dsn) == counts_e1
        assert repo.get_balances() == balances_e1
        for asset in ALL_ASSETS:
            assert repo.get_asset_conservation_sum(asset) == Decimal("0")

        assert snap2.by_asset["BTC"].price_try == Decimal("3325000")
        assert snap2.by_asset["USDC"].price_try == Decimal("30.45")
        # Equity drop: 9 BTC * -175,000 + 100,000 USDC * -4.55 = -2,030,000 -> 75,720,000 TRY
        assert snap2.house_equity_try == Decimal("75720000")
        assert snap2.total_assets_try - snap2.customer_liabilities_try == snap2.house_equity_try

        px_last_2 = valuation_svc.get_px_last()
        assert Decimal(px_last_2["BTC/USDT"]["price"]) == Decimal("95000")
        assert Decimal(px_last_2["BTC/USDT"]["price_try"]) == Decimal("3325000")
        assert Decimal(px_last_2["USDC/USDT"]["price"]) == Decimal("0.87")
        assert Decimal(px_last_2["USDC/USDT"]["price_try"]) == Decimal("30.45")

        # ------------------------------------------------------------------
        # Staleness propagation check (USDT/TRY stale -> all non-TRY stale)
        # ------------------------------------------------------------------
        stale_snap = valuation_svc.engine.compute_valuation(E2 + timedelta(seconds=180))
        assert "USDT/TRY" in stale_snap.stale_inputs
        for asset in ("BTC", "ETH", "USDT", "USDC", "SOL", "FTT"):
            assert stale_snap.by_asset[asset].stale is True
            assert "USDT/TRY" in stale_snap.by_asset[asset].stale_inputs
        assert stale_snap.by_asset["TRY"].stale is False

        # ------------------------------------------------------------------
        # Restart & batch_seq idempotency check
        # ------------------------------------------------------------------
        restarted = ValuationService(
            stream_client=stream_client,
            dsn=seeded_e2e_dsn,
            pricing_config_path=PRICING_PATH,
            consumer_name="e2e-val-restarted",
        )
        restarted.initialize(load_prices_from_pg=True)
        assert restarted.engine.reconcile_with_ledger(seeded_e2e_dsn) is True

        # Replay historical ledger_committed messages directly -> batch_seq <= last ignores all
        raw_committed = redis_db3.xrange(stream_client.stream_key(STREAM_LEDGER_COMMITTED))
        assert len(raw_committed) >= 2
        for _msg_id, raw_fields in raw_committed:
            env = EventEnvelope.from_redis_fields(raw_fields)
            applied = restarted.engine.apply_ledger_committed(env.payload, dsn=seeded_e2e_dsn)
            assert applied is False

        assert restarted.engine.reconcile_with_ledger(seeded_e2e_dsn) is True
        assert restarted.engine.compute_valuation(E2).house_equity_try == Decimal("75720000")
    finally:
        writer.close()
