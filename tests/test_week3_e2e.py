"""End-to-end Week 3 tests: simulator CLI, FTX replay backpressure, OVERDUE detection, and determinism.

Isolation: PostgreSQL `demoborsa_risk_test_sim` and Redis `redis://localhost:6379/5`.
"""

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
import redis

from events.migrations import bootstrap_week2_accounts, ensure_test_database
from events.streams import (
    STREAM_PRICES,
    STREAM_TRADES,
    STREAM_TRANSFERS,
    StreamClient,
)
from ledger.repository import LedgerRepository
from ledger.writer import LedgerWriter, WriterConfig
from simulator.archive import resolve_price_series
from simulator.generator import TrafficGenerator
from simulator.models import ReplayStats, ScenarioConfig, ScenarioShock, load_scenario
from simulator.runner import SimulatorRunner
from valuation.models import ValuationSnapshot
from valuation.service import ValuationService

ADMIN_DSN = "postgresql://risk:riskpass@localhost:5432/postgres"
SIM_DB_NAME = "demoborsa_risk_test_sim"
SIM_REDIS_URL = "redis://localhost:6379/5"

REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_PATH = REPO_ROOT / "seed.yaml"
LOCATIONS_PATH = REPO_ROOT / "config" / "locations.yaml"
PRICING_PATH = REPO_ROOT / "config" / "pricing.yaml"
ALL_ASSETS = ("BTC", "ETH", "USDT", "USDC", "SOL", "FTT", "TRY")


@pytest.fixture(scope="session")
def sim_db_dsn() -> str:
    return ensure_test_database(ADMIN_DSN, SIM_DB_NAME)


def _reset_db(dsn: str) -> None:
    bootstrap_week2_accounts(dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)
    with psycopg.connect(dsn) as conn:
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
    bootstrap_week2_accounts(dsn, seed_path=SEED_PATH, locations_path=LOCATIONS_PATH)


@pytest.fixture()
def redis_db5() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(SIM_REDIS_URL)
    client.flushdb()
    try:
        yield client
    finally:
        client.flushdb()
        client.close()


def _run_ftx_pipeline(
    dsn: str,
    redis_client: redis.Redis,
    *,
    run_id: str,
    seed: int,
    max_epochs: int = 45,
) -> dict[str, Any]:
    """Run a clean FTX freeze-window replay under live LedgerWriter backpressure."""
    _reset_db(dsn)
    redis_client.flushdb()

    base_ftx = load_scenario("ftx")
    # 5 pre-freeze epochs + 40 frozen epochs (crosses 30m offshore_ftx SLA -> OVERDUE)
    freeze_window = ScenarioConfig(
        name=base_ftx.name,
        description="FTX freeze window for E2E determinism verification",
        mode="crisis",
        start_time=datetime(2022, 11, 7, 23, 55, 0, tzinfo=timezone.utc),
        end_time=datetime(2022, 11, 8, 1, 0, 0, tzinfo=timezone.utc),
        epoch_seconds=60,
        assets=base_ftx.assets,
        archive_pairs=base_ftx.archive_pairs,
        fallback_prices_usdt=base_ftx.fallback_prices_usdt,
        base_events_per_day=2880,
        shocks=(
            ScenarioShock(
                label="ftx_freeze_window",
                start_offset_minutes=5,
                withdrawal_multiplier=Decimal("5.0"),
                deposit_multiplier=Decimal("0.3"),
                frozen_accounts=("assets:offshore_ftx",),
                liquidity_spread_multiplier=Decimal("4.0"),
            ),
        ),
    )

    price_series = resolve_price_series(freeze_window, allow_download=False, seed=seed)
    generator = TrafficGenerator(
        freeze_window,
        seed=seed,
        run_id=run_id,
        events_per_day_override=2880,
    )

    writer_redis = redis.Redis.from_url(SIM_REDIS_URL)
    sim_stream = StreamClient(redis_client, run_id=run_id)
    val_stream = StreamClient(redis_client, run_id=run_id)

    writer = LedgerWriter(
        dsn,
        writer_redis,
        run_id=run_id,
        consumer_name=f"e2e-writer-{run_id}",
        config=WriterConfig(batch_size=500, flush_interval_ms=25, block_ms=20),
    )
    valuation = ValuationService(
        stream_client=val_stream,
        dsn=dsn,
        pricing_config_path=PRICING_PATH,
        consumer_name=f"e2e-val-{run_id}",
    )
    valuation.initialize()

    stop_writer = threading.Event()
    writer_errors: list[BaseException] = []

    def _writer_loop() -> None:
        try:
            while not stop_writer.is_set():
                writer.run_once()
        except BaseException as exc:  # pragma: no cover - defensive capture
            writer_errors.append(exc)
            runner.request_stop()

    runner = SimulatorRunner(
        freeze_window,
        price_series,
        generator,
        sim_stream,
        mode="replay",
        speed=0,
        max_lag_epochs=5,
        backpressure_enabled=True,
        backpressure_timeout_s=20.0,
    )
    writer_thread = threading.Thread(target=_writer_loop, daemon=True)
    writer_thread.start()

    try:
        stats: ReplayStats = runner.run(max_epochs=max_epochs, seed=seed)

        # Wait briefly for the writer thread to catch up to the final epoch barrier
        expected_wm = freeze_window.start_time.replace(second=0, microsecond=0)
        epochs = list(freeze_window.iter_epochs(max_epochs=max_epochs))
        final_epoch = epochs[-1]
        deadline = time.monotonic() + 15.0
        while writer.committed_watermark < final_epoch and time.monotonic() < deadline:
            time.sleep(0.02)

        stop_writer.set()
        writer_thread.join(timeout=5.0)
        assert not writer_errors, f"Writer thread failed: {writer_errors}"
        writer.process_available(autoclaim=False)
        assert writer.committed_watermark == final_epoch
        assert not writer.has_late_events
        assert expected_wm <= writer.committed_watermark

        # Drain all prices and ledger_committed into ValuationService
        for _ in range(10):
            valuation.process_once(count=1000, block_ms=0)
            if valuation.engine.last_evaluated_epoch == final_epoch:
                break

        assert valuation.engine.last_evaluated_epoch == final_epoch
        assert valuation.engine.reconcile_with_ledger(dsn) is True
        assert valuation.latest_snapshot is not None
        snap: ValuationSnapshot = valuation.latest_snapshot

        repo = LedgerRepository(dsn=dsn)
        conservation = {asset: repo.get_asset_conservation_sum(asset) for asset in ALL_ASSETS}
        balances = {
            (b.account_code, b.asset): b.signed_balance
            for b in repo.get_balances()
        }
        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT correlation_id, source_account_code, asset, amount, expected_by, status
                    FROM internal_transfers
                    WHERE source_account_code = 'assets:offshore_ftx'
                      AND status = 'INITIATED'
                      AND expected_by < %s
                    ORDER BY correlation_id
                    """,
                    (final_epoch,),
                )
                overdue_ftx = cur.fetchall()

        return {
            "stats": stats,
            "snapshot": snap,
            "conservation": conservation,
            "balances": balances,
            "overdue_ftx": overdue_ftx,
            "px_last": valuation.get_px_last(),
        }
    finally:
        stop_writer.set()
        if writer_thread.is_alive():
            writer_thread.join(timeout=2.0)
        writer.close()
        writer_redis.close()


def test_simulator_cli_ftx_dry_run_and_redis_publish(redis_db5: redis.Redis) -> None:
    dry = subprocess.run(
        [
            sys.executable,
            "-W",
            "error",
            "-m",
            "simulator",
            "--scenario",
            "ftx",
            "--seed",
            "42",
            "--speed",
            "0",
            "--max-epochs",
            "10",
            "--events-per-day",
            "1440",
            "--dry-run",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert dry.returncode == 0, dry.stderr
    dry_stats = json.loads(dry.stdout.strip())
    assert dry_stats["scenario"] == "ftx"
    assert dry_stats["mode"] == "replay"
    assert dry_stats["epochs_emitted"] == 10
    assert dry_stats["price_events"] > 0
    assert dry_stats["transfer_events"] > 0
    assert dry_stats["barriers_emitted"] == 0

    live_pub = subprocess.run(
        [
            sys.executable,
            "-W",
            "error",
            "-m",
            "simulator",
            "--scenario",
            "ftx",
            "--seed",
            "42",
            "--speed",
            "0",
            "--max-epochs",
            "5",
            "--events-per-day",
            "1440",
            "--no-backpressure",
            "--run-id",
            "cli-smoke",
            "--redis-url",
            SIM_REDIS_URL,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert live_pub.returncode == 0, live_pub.stderr
    pub_stats = json.loads(live_pub.stdout.strip())
    assert pub_stats["run_id"] == "cli-smoke"
    assert pub_stats["epochs_emitted"] == 5
    assert pub_stats["barriers_emitted"] == 15  # 3 streams * 5 epochs

    client = StreamClient(redis_db5, run_id="cli-smoke")
    assert redis_db5.xlen(client.stream_key(STREAM_PRICES)) > 5
    assert redis_db5.xlen(client.stream_key(STREAM_TRANSFERS)) >= 5
    assert redis_db5.xlen(client.stream_key(STREAM_TRADES)) >= 5


def test_ftx_replay_end_to_end_determinism_backpressure_and_overdue(
    sim_db_dsn: str,
    redis_db5: redis.Redis,
) -> None:
    run1 = _run_ftx_pipeline(sim_db_dsn, redis_db5, run_id="ftx-det-1", seed=42, max_epochs=45)
    run2 = _run_ftx_pipeline(sim_db_dsn, redis_db5, run_id="ftx-det-2", seed=42, max_epochs=45)

    s1: ReplayStats = run1["stats"]
    s2: ReplayStats = run2["stats"]
    assert s1.epochs_emitted == s2.epochs_emitted == 45
    assert s1.price_events == s2.price_events > 0
    assert s1.transfer_events == s2.transfer_events > 0
    assert s1.trade_events == s2.trade_events
    assert s1.barriers_emitted == s2.barriers_emitted == 135
    assert s1.frozen_transfers_initiated == s2.frozen_transfers_initiated >= 1

    # Accounting conservation zero-sum across all assets
    for asset in ALL_ASSETS:
        assert run1["conservation"][asset] == Decimal("0")
        assert run2["conservation"][asset] == Decimal("0")

    # Exact balance sheet & MTM valuation determinism across independent runs (NFR-3)
    assert run1["balances"] == run2["balances"]

    snap1: ValuationSnapshot = run1["snapshot"]
    snap2: ValuationSnapshot = run2["snapshot"]
    assert snap1.as_of == snap2.as_of
    assert snap1.total_assets_try == snap2.total_assets_try
    assert snap1.customer_liabilities_try == snap2.customer_liabilities_try
    assert snap1.house_equity_try == snap2.house_equity_try
    assert snap1.total_assets_try - snap1.customer_liabilities_try == snap1.house_equity_try
    assert snap1.by_counterparty == snap2.by_counterparty
    assert snap1.by_location == snap2.by_location
    assert {k: v.house_equity_try for k, v in snap1.by_asset.items()} == {
        k: v.house_equity_try for k, v in snap2.by_asset.items()
    }

    # Frozen FTX recovery transfers stayed INITIATED past expected_by (OVERDUE signal)
    assert len(run1["overdue_ftx"]) >= 1
    assert len(run1["overdue_ftx"]) == len(run2["overdue_ftx"])
    assert "BTC/USDT" in run1["px_last"]
    assert "FTT/USDT" in run1["px_last"]
